"""Server-side structure rule for thread and comment markdown
(plan_thread_reactions_list_and_card_body_2026-12-05.md §9a, G2).

Defence in depth for direct API callers: refuse to SAVE markdown whose
structure is extreme enough to freeze or crash a browser renderer. The
browser has two stricter layers in front of this one (the display guard and
the composer check, G1, `renphil-hub-frontend/src/lib/threadMarkdown.ts`).
This is the loosest of the three: it must never refuse a body that the
browser composer accepts. That promise is pinned by the shared fixture
corpus (`tests/fixtures/threadMarkdownCorpus.json`), not by comparing
numbers.

How the promise is kept:

- The pre-parse counts below are a line-for-line port of the browser's
  `prescanViolation` (nesting chain, unclosed `[`, open `:::name` blocks,
  `www.` per whitespace-free run, `<?` / `<!` openers per block), run on the
  text's UTF-16 code units exactly as JavaScript sees them. Same counts,
  higher limits, so a body under the browser's `FULL_PROFILE` limits is
  under these too.
- The browser's table budget is measured on a parsed tree. Here a table is
  found without a parser and counted as columns x rows (`_TableCounter`).
  It is deliberately narrow: it only counts top-level tables (header row at
  column 0 starting a paragraph after a blank line, rows up to anything
  that might start another block) that appear BEFORE the first line whose
  first character after container prefixes is `<` or that begins a run of
  3+ backticks, tildes or colons. From that line on, table counting is off
  for the rest of the text, because fences, HTML blocks and directive
  containers decide what is a table and are not modelled here. So a caller
  can switch the table rule off with a short prefix. It exists to stop
  plain or accidental giant tables; the browser's display guard is the
  real protection. Every ambiguous case counts fewer cells. That it never
  counts more than the browser is checked by the corpus, the tests' cases
  and the G2 review's random differentials against the real parser, not
  proven. The limit is 10x the browser's.

Not ported: the browser's post-parse tree depth and element budgets (they
need a parser). Inline emphasis nests are therefore accepted here; the
browser still shows them unformatted.

Linear time: every character is visited a constant number of times (one
backward look per line for a thematic break, one forward scan of the
leading marker chain, one scan of the line body, and for table counting a
bounded number of further scans of the current line plus one of the
previous line). No regex, no recursion. `structure_violation` never raises.
"""

from __future__ import annotations

from array import array
from typing import Literal

StructureRule = Literal["nesting", "brackets", "directives", "www", "html", "table"]

# ---------------------------------------------------------------------------
# Limits. Each is several times the browser's FULL_PROFILE value (open post,
# comments and composer; `threadMarkdown.ts`). The corpus pins which hostile
# fixtures must still be refused, which caps how loose each one can be.
# ---------------------------------------------------------------------------

# Browser FULL 64. Same estimate: chained container markers at the start of a
# line plus half the whitespace columns inside the chain. 128 is 2x the
# browser and about 4x the deepest list the open post still formats (its tree
# depth budget of 64 is about 31 list levels); a hand-written 6-level list
# scores 6. Must stay below 228, the score of the corpus's pinned reject
# `space-dash-5000`.
MAX_NESTING = 128

# Browser FULL 128. 4x. Unclosed `[` across the whole text (a `]` closes
# one). 512 unclosed is over 10% of a 5,000-character body made of bare `[`.
MAX_BRACKETS = 512

# Browser FULL 4. 4x. Open `:::name` container-directive lines. The only
# directive threads support is the TEXT directive `:color[...]`, so a real
# post opens none; documentation snippets close theirs. Must stay below 22,
# the corpus's pinned reject `dir-22-lines-*`.
MAX_OPEN_DIRECTIVES = 16

# Browser FULL 8. 4x. `www.` occurrences in one run without whitespace.
MAX_WWW_PER_RUN = 32

# Browser FULL 32. 4x. Inline HTML openers (`<?`, `<!` + letter, `<!-`,
# `<![`) in one block, reset at a blank line. A 30-line HTML sample with a
# doctype and comments has a handful.
MAX_HTML_OPENERS = 128

# Browser FULL 2,500 cells (columns x rows, header row included, all tables
# together, measured on the parsed tree). 10x. A 5,000-character body can
# hold at most about 2,500 written cells (`a|` each), so only padded,
# unwritten cells (many header columns over short rows) can reach this.
MAX_TABLE_CELLS = 25_000


def _units(text: str) -> array:
    """The UTF-16 code units of `text`, as JavaScript's `charCodeAt` sees
    them (lone surrogates included), so every count and column below matches
    the browser's scan exactly."""
    raw = text.encode("utf-16-le", "surrogatepass")
    units = array("H")
    units.frombytes(raw)
    return units


def normalize_newlines(text: str) -> str:
    """CRLF and lone CR to LF: the comparison base for "is this body
    unchanged from the stored one" (G2's edit exemption)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def same_body(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    return normalize_newlines(a) == normalize_newlines(b)


def structure_violation(text: str) -> StructureRule | None:
    """The first structure rule `text` breaks, or None. Never raises: any
    unexpected input (not a string, odd code units) is accepted, because the
    browser's display guard still protects every reader."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return _scan(_units(text))
    except Exception:  # pragma: no cover - defensive; the scan is total
        return None


def _scan(s: array) -> StructureRule | None:
    n = len(s)

    def code(i: int) -> int:
        # JavaScript's charCodeAt is NaN out of range; -1 plays that part
        # (never equal to any character, and "blank" where NaN is).
        return s[i] if 0 <= i < n else -1

    def is_space_tab(c: int) -> bool:
        return c == 32 or c == 9

    def is_blank(c: int) -> bool:
        return c == 32 or c == 9 or c == 10 or c == 13 or c == -1

    def is_digit(c: int) -> bool:
        return 48 <= c <= 57

    brackets = 0
    open_directives = 0
    html_openers = 0

    # Table state (server only; see `_TableCounter`).
    tables = _TableCounter(s)

    line_start = 0
    while line_start <= n:
        line_end = line_start
        while line_end < n and s[line_end] != 10 and s[line_end] != 13:
            line_end += 1

        # ---- browser pre-scan port (threadMarkdown.ts prescanViolation) ----

        # A thematic-break suffix (possibly after container markers: `> ---`).
        chain_end = line_end
        j = line_end - 1
        while j >= line_start and is_space_tab(s[j]):
            j -= 1
        mark = s[j] if j >= line_start else -1
        if mark in (45, 42, 95):
            count = 0
            first = j
            while j >= line_start and (s[j] == mark or is_space_tab(s[j])):
                if s[j] == mark:
                    count += 1
                    first = j
                j -= 1
            if count >= 3:
                chain_end = first

        # The leading container-marker chain.
        markers = 0
        ws_cols = 0
        col = 0
        marker_blank = False
        i = line_start
        while i < chain_end:
            c = s[i]
            if c == 32 or c == 9:
                width = 4 - (col % 4) if c == 9 else 1
                ws_cols += width - 1 if marker_blank else width
                marker_blank = False
                col += width
                i += 1
                continue
            nxt = -1
            if c == 62:
                nxt = i + 1
            elif c in (45, 42, 43) and is_blank(code(i + 1)):
                nxt = i + 1
            elif is_digit(c):
                k = i
                while k < chain_end and k - i < 9 and is_digit(s[k]):
                    k += 1
                if code(k) in (46, 41) and is_blank(code(k + 1)):
                    nxt = k + 1
            elif c == 91 and code(i + 1) == 94:
                # `[^label]:` footnote definition (label up to 999 units).
                k = i + 2
                while k < chain_end and k - i - 2 < 999:
                    d = s[k]
                    if d == 92 and k + 1 < chain_end:
                        k += 2
                        continue
                    if d in (93, 91, 32, 9):
                        break
                    k += 1
                if k > i + 2 and code(k) == 93 and code(k + 1) == 58:
                    nxt = k + 2
            if nxt < 0:
                break
            markers += 1
            marker_blank = True
            col += nxt - i
            i = nxt
            if markers + ws_cols // 2 > MAX_NESTING:
                return "nesting"

        # A container-directive fence right after the container prefix.
        if chain_end == line_end and i < line_end and s[i] == 58:
            k = i
            while k < line_end and s[k] == 58:
                k += 1
            if k - i >= 3:
                if k < line_end and not is_space_tab(s[k]):
                    open_directives += 1
                    if open_directives > MAX_OPEN_DIRECTIVES:
                        return "directives"
                else:
                    while k < line_end and is_space_tab(s[k]):
                        k += 1
                    if k == line_end and open_directives > 0:
                        open_directives -= 1

        # A blank line ends the block: inline HTML openers start over.
        blank_line = True
        for k in range(line_start, line_end):
            if not is_space_tab(s[k]):
                blank_line = False
                break
        if blank_line:
            html_openers = 0

        # Brackets (carried across lines), `www.` per whitespace-free run and
        # inline HTML openers per block.
        www_run = 0
        k = line_start
        while k < line_end:
            c = s[k]
            if c == 92:
                k += 1
            elif c == 60:
                d = code(k + 1)
                if d == 63:
                    html_openers += 1
                elif d == 33:
                    e = code(k + 2)
                    if 97 <= (e | 32) <= 122 or e == 45 or e == 91:
                        html_openers += 1
                if html_openers > MAX_HTML_OPENERS:
                    return "html"
            elif c == 32 or c == 9:
                www_run = 0
            elif (
                (c | 32) == 119
                and (code(k + 1) | 32) == 119
                and (code(k + 2) | 32) == 119
                and code(k + 3) == 46
            ):
                www_run += 1
                if www_run > MAX_WWW_PER_RUN:
                    return "www"
            elif c == 91:
                brackets += 1
                if brackets > MAX_BRACKETS:
                    return "brackets"
            elif c == 93 and brackets > 0:
                brackets -= 1
            k += 1

        # ---- table size (server only) ----
        if tables.line(line_start, line_end, blank_line):
            return "table"

        # CRLF is one line break, not a line break plus an empty line.
        line_start = line_end + 2 if code(line_end) == 13 and code(line_end + 1) == 10 else line_end + 1
    return None


class _TableCounter:
    """Counts GFM table cells (columns x rows, header row included) without a
    parser, only where the browser builds a table with at least that many
    cells. Every rule below can only LOWER the count:

    - OFF switch: the first non-blank line whose first character after
      container prefixes and indentation is `<`, or that begins a run of 3+
      backticks, tildes or colons (a fence, a would-be fence, a directive
      container), ends any open table and turns counting off for the rest of
      the text. What follows such a line depends on constructs this counter
      does not model, so it does not guess.
    - A header row must start at column 0, right after a blank line or at
      the start of the text, and must not look like the start of any other
      block (nor begin with `[`, `:` or `=`). So it is never a lazy
      continuation line, and never inside a list item, quote or footnote
      definition (those need a marker or indentation).
    - The delimiter row is the next line: at most 3 spaces of indentation,
      not a list item (`- |-|-|`), every cell `[:]-+[:]`, at least one `|`,
      and the same number of cells as the header row.
    - Body rows are the following lines up to a blank line or a line that
      is indented 4+ or might start another block (also `[`, `:`, `=`).
      Each counts the header's columns, as the browser pads or truncates
      every row to that width. A row without a `|` is still a row (GFM
      agrees; the corpus's `table-192-*` rejects depend on it).
    """

    __slots__ = ("s", "cells", "cols", "off", "prev_blank", "cand_start", "cand_end")

    def __init__(self, s: array) -> None:
        self.s = s
        self.cells = 0
        self.cols = 0  # > 0 while inside a table body
        self.off = False
        self.prev_blank = True  # the start of the text counts as a blank line
        self.cand_start = -1  # the previous line, when it can be a header row
        self.cand_end = -1

    def line(self, start: int, end: int, blank: bool) -> bool:
        """Feed one line; True once the cell count is over the limit."""
        if self.off:
            return False
        s = self.s
        if blank:
            self.cols = 0
            self.cand_start = self.cand_end = -1
            self.prev_blank = True
            return False

        inner = _inner_start(s, start, end)
        if inner < end:
            c = s[inner]
            run = inner
            while run < end and s[run] == c:
                run += 1
            if c == 60 or (c in (96, 126, 58) and run - inner >= 3):
                self.off = True
                self.cols = 0
                return False

        indent = _indent(s, start, end)
        if self.cols > 0:
            if indent is not None and _can_be_row(s, start + indent, end):
                self.cells += self.cols
                return self.cells > MAX_TABLE_CELLS
            self.cols = 0  # the table ends; this line is looked at below

        cand_start, cand_end = self.cand_start, self.cand_end
        self.cand_start = self.cand_end = -1
        prev_blank = self.prev_blank
        self.prev_blank = False

        if cand_start >= 0 and indent is not None and not _is_list_marker(s, start + indent, end):
            cols = _delimiter_cells(s, start, end)
            if cols > 0 and _header_cells(s, cand_start, cand_end) == cols:
                self.cols = cols
                self.cells += cols  # the header row
                return self.cells > MAX_TABLE_CELLS

        if prev_blank and indent == 0 and _can_be_row(s, start, end):
            self.cand_start, self.cand_end = start, end
        return False


def _indent(s: array, start: int, end: int) -> int | None:
    """Leading spaces when there are at most 3 (a tab counts as 4), else None
    (indented code, or deeper, which this rule never treats as a table)."""
    k = start
    cols = 0
    while k < end and (s[k] == 32 or s[k] == 9):
        cols += 4 if s[k] == 9 else 1
        if cols > 3:
            return None
        k += 1
    return k - start


def _is_list_marker(s: array, k: int, end: int) -> bool:
    """A bullet (`-`, `*`, `+`) or ordered (`1.`, `1)`) list marker at `k`."""
    if k >= end:
        return False
    c = s[k]
    if c in (45, 42, 43):
        return k + 1 >= end or s[k + 1] == 32 or s[k + 1] == 9
    m = k
    while m < end and m - k < 9 and 48 <= s[m] <= 57:
        m += 1
    if m > k and m < end and s[m] in (46, 41):
        return m + 1 >= end or s[m + 1] == 32 or s[m + 1] == 9
    return False


def _inner_start(s: array, start: int, end: int) -> int:
    """The first position after the line's container prefixes (blanks, `>`,
    list markers, `[^label]:`), in one forward pass."""
    k = start
    while k < end:
        c = s[k]
        if c == 32 or c == 9 or c == 62:
            k += 1
            continue
        if _is_list_marker(s, k, end):
            while k < end and s[k] not in (32, 9):
                k += 1
            continue
        if c == 91 and k + 1 < end and s[k + 1] == 94:
            m = k + 2
            while m < end and m - k - 2 < 999:
                d = s[m]
                if d == 92 and m + 1 < end:
                    m += 2
                    continue
                if d in (93, 91, 32, 9):
                    break
                m += 1
            if m > k + 2 and m + 1 < end and s[m] == 93 and s[m + 1] == 58:
                k = m + 2
                continue
        break
    return k


def _can_be_row(s: array, start: int, end: int) -> bool:
    """`start` is past at most 3 spaces of indentation. False for anything
    that might start another block (quote, heading, fence, HTML, list item,
    thematic break) and, to stay on the safe side, for `[` (definitions,
    footnotes), `:` (directives) and `=` (setext underlines)."""
    if start >= end:
        return False
    c = s[start]
    if c in (62, 35, 96, 126, 60, 91, 58, 61, 32, 9):
        return False
    if _is_list_marker(s, start, end):
        return False
    if c in (45, 42, 95):
        count = 0
        for m in range(start, end):
            if s[m] == c:
                count += 1
            elif s[m] != 32 and s[m] != 9:
                return True
        return count < 3
    return True


def _delimiter_cells(s: array, start: int, end: int) -> int:
    """Cells in a GFM delimiter row (`| --- | :-: |`, `-|-`), or 0. Needs at
    least one `|`; each cell is optional blanks, optional `:`, one or more
    `-`, optional `:`, optional blanks. A leading and a trailing pipe are
    optional."""
    k = start
    while k < end and (s[k] == 32 or s[k] == 9):
        k += 1
    last = end - 1
    while last >= k and (s[last] == 32 or s[last] == 9):
        last -= 1
    if last < k:
        return 0
    has_pipe = False
    if s[k] == 124:
        has_pipe = True
        k += 1
    stop = last + 1
    if last >= k and s[last] == 124:
        has_pipe = True
        stop = last
    if stop <= k:
        return 0
    cells = 0
    m = k
    while True:
        # One cell: [ws] [:] -+ [:] [ws]
        while m < stop and (s[m] == 32 or s[m] == 9):
            m += 1
        if m < stop and s[m] == 58:
            m += 1
        dashes = 0
        while m < stop and s[m] == 45:
            dashes += 1
            m += 1
        if dashes == 0:
            return 0
        if m < stop and s[m] == 58:
            m += 1
        while m < stop and (s[m] == 32 or s[m] == 9):
            m += 1
        cells += 1
        if m == stop:
            break
        if s[m] != 124:
            return 0
        has_pipe = True
        m += 1
    return cells if has_pipe else 0


def _header_cells(s: array, start: int, end: int) -> int:
    """Cells in a header row: split on unescaped `|`, a leading and a
    trailing pipe not opening a cell."""
    k = start
    while k < end and (s[k] == 32 or s[k] == 9):
        k += 1
    last = end - 1
    while last >= k and (s[last] == 32 or s[last] == 9):
        last -= 1
    if last < k:
        return 0
    if last == k and s[k] == 124:
        return 0  # a lone `|` is no header row (the browser builds no table)
    pipes = 0
    leading = s[k] == 124
    trailing = False
    m = k
    while m <= last:
        c = s[m]
        if c == 92:
            m += 2
            continue
        if c == 124:
            pipes += 1
            if m == last:
                trailing = True
        m += 1
    cells = pipes + 1
    if leading:
        cells -= 1
    if trailing and (not leading or last > k):
        cells -= 1
    return max(cells, 0)
