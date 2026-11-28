"""
Program filter, step PF-3 (plan_airtable_program_filter_2026-11-25.md §4.4-§4.7, §7).

PF-2 (`test_airtable_program_filter.py`) covers the settings, the pure
matcher and `program_access_for_user`. This module covers what PF-3 made
filter:

* `RowFilterTests`: the `RowFilter` object (gate, AND, All Scopes, fail
  closed on a missing access).
* `CachedPathScenarioTests`: every cached path of §4.4 (rows, full rows,
  metric, chart, drill-down, the chart preview's cached branch) under the
  same scenario table: email alone, program alone, both (AND), All Scopes
  with the email filter on, blocked (A3, All Scopes included, cache never
  read), no programs.
* `CachedPathPropertyTests`: two viewers sharing one cached entry, the
  program column never reaching the client unless selected, aggregates
  agreeing with drill-down rows.
* `LivePathTests`: `fetch_widget_rows`, `preview_widget_config`, the live
  branch of `preview_widget_chart`. The fake Airtable here EVALUATES the
  formula the service sends (the coarse program clause and the email
  clause), so "Python removes what the clause over-fetches" is real.
* `CoarseClauseTests`: the clause never drops a row `program_match` accepts
  (randomized, non-ASCII included), and `_DANGER_CHARS` is complete for the
  running Unicode tables.
* `CacheKeyTests`: filter off gives the exact key of the committed (pre-PF-3)
  function, pinned as literals; filter on changes only the Table key; every
  warm path lands on the key its reader uses (service and HTTP: warm-on-save
  and the cron refresh).
* `ProgramFilterHttpTests`: the five viewer routes for viewers with
  different programs, an admin (All Scopes) and a viewer with none; the
  access computed in the request's `to_thread` step only when the filter is
  on; the previews (body settings, caller's programs, PF-1 gate unchanged);
  the Agent's index snapshot and personal context.

Airtable is never called. Same fixture conventions as
`test_airtable_personalize.py` / `test_airtable_widget_cache.py`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

from requests.exceptions import RequestException

from tests.test_airtable_widget_cache import (  # noqa: E402  (sets env defaults first)
    FAKE_URL,
    FakeCacheService,
    _AirtableCacheFixture,
    make_fake_api_class,
)

from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.role import RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.helpers import airtable_personalize as ap  # noqa: E402
from app.helpers.airtable_program_filter import (  # noqa: E402
    ProgramAccess,
    normalize_program,
    program_match,
)
from app.services import airtable_row_filter as arf  # noqa: E402
from app.services.airtable_row_filter import (  # noqa: E402
    ProgramFilter,
    RowFilter,
    program_cache_column,
    program_coarse_clause,
)
from app.services.airtable_service import AirtableService  # noqa: E402
from app.services.cache_service import build_key  # noqa: E402
from app.services.gridstack_service import (  # noqa: E402
    AIRTABLE_CHART_WIDGET_TYPE,
    AIRTABLE_METRIC_WIDGET_TYPE,
    AIRTABLE_WIDGET_TYPE,
)

NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)

# ══════════════════════════════════════════════════════════════════════
#   Shared data
# ══════════════════════════════════════════════════════════════════════


def _rec(rid: str, **fields: Any) -> dict:
    return {"id": rid, "fields": {k: v for k, v in fields.items() if v is not None}}


RECORDS = [
    _rec("r0", Name="Alpha", Owner="a@example.com", Program="AI", Amount=1),
    _rec("r1", Name="Bravo", Owner="b@example.com", Program=["AI", "Bio"], Amount=2),
    _rec("r2", Name="Charlie", Owner="a@example.com", Program="Bio; Climate", Amount=4),
    _rec("r3", Name="Delta", Owner="a@example.com", Program=None, Amount=8),
    _rec("r4", Name="Echo", Owner="b@example.com", Program="Climate", Amount=16),
    _rec("r5", Name="Foxtrot", Owner="a@example.com", Program="AI Lab", Amount=32),
]
NAME_OF = {r["id"]: r["fields"]["Name"] for r in RECORDS}
ID_OF = {v: k for k, v in NAME_OF.items()}
AMOUNT_OF = {r["id"]: r["fields"]["Amount"] for r in RECORDS}
ALL_IDS = frozenset(NAME_OF)


def _access(*names: str) -> ProgramAccess:
    return ProgramAccess(names=frozenset(normalize_program(n) for n in names))


AI = _access("AI")
BIO = _access("Bio")
ALL = ProgramAccess(unrestricted=True)
NONE = ProgramAccess()


def _pf(access: ProgramAccess | None, column: str | None = "Program") -> ProgramFilter:
    return ProgramFilter(enabled=True, column=column, access=access)


# (name, personalize_enabled, email, program_filter, expected ids or None=blocked)
SCENARIOS: list[tuple[str, bool, str, ProgramFilter | None, frozenset | None]] = [
    ("no filter", False, "a@example.com", None, ALL_IDS),
    ("email alone", True, "a@example.com", None, frozenset({"r0", "r2", "r3", "r5"})),
    ("program alone AI", False, "a@example.com", _pf(AI), frozenset({"r0", "r1"})),
    ("program alone Bio", False, "a@example.com", _pf(BIO), frozenset({"r1", "r2"})),
    ("both AND (a@, AI)", True, "a@example.com", _pf(AI), frozenset({"r0"})),
    ("both AND (b@, Bio)", True, "b@example.com", _pf(BIO), frozenset({"r1"})),
    ("All Scopes, email on", True, "a@example.com", _pf(ALL), frozenset({"r0", "r2", "r3", "r5"})),
    ("All Scopes, email off", False, "a@example.com", _pf(ALL), ALL_IDS),
    ("no programs", False, "a@example.com", _pf(NONE), frozenset()),
    ("blocked: blank field", False, "a@example.com", _pf(AI, column=""), None),
    ("blocked: blank field, All Scopes", False, "a@example.com", _pf(ALL, column="  "), None),
    ("blocked: access not computed", False, "a@example.com", _pf(None), None),
    ("blocked: email on, no email", True, "", _pf(ALL), None),
]


def _settings(**overrides: Any) -> SimpleNamespace:
    base = dict(
        AIRTABLE_API_KEY="fake-master-key",
        AIRTABLE_CACHE_TTL_SECONDS=1800,
        AIRTABLE_CACHE_MAX_ROWS=10_000,
        AIRTABLE_CACHE_MAX_BYTES=5_000_000,
        AIRTABLE_CACHE_MIN_REFRESH_SECONDS=240,
        AIRTABLE_CACHE_REFRESH_LOCK_SECONDS=300,
        AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS=60,
        AIRTABLE_CACHE_REFRESH_NEGATIVE_TTL_SECONDS=900,
        AIRTABLE_SCHEMA_CACHE_TTL_SECONDS=21_600,
        AIRTABLE_WIDGET_FULL_VIEW_MAX_ROWS=10_000,
        AIRTABLE_WIDGET_FULL_VIEW_PAGE_SIZE=100,
        AIRTABLE_CHART_DEFAULT_MAX_GROUPS=10,
        AIRTABLE_CHART_MAX_GROUPS=50,
        AIRTABLE_CACHE_LOCK_RETRY_MAX_ATTEMPTS=4,
        AIRTABLE_CACHE_LOCK_RETRY_BASE_INTERVAL_SECONDS=0.0,
        AIRTABLE_CACHE_BASE_LOCK_JITTER_MIN_SECONDS=0.0,
        AIRTABLE_CACHE_BASE_LOCK_JITTER_MAX_SECONDS=0.0,
        AIRTABLE_CACHE_FINGERPRINT_LOCK_JITTER_GAP_SECONDS=0.0,
        AIRTABLE_CACHE_FINGERPRINT_LOCK_JITTER_RANGE_SECONDS=0.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _SpyCache(FakeCacheService):
    """`FakeCacheService` that records every `get`, so a test can prove a
    blocked request never read the cache."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.gets: list[str] = []

    async def get(self, key: str):
        self.gets.append(key)
        return await super().get(key)

    def row_keys(self) -> list[str]:
        return [
            k for k in self.store
            if ":widget_rows:" in k and not k.endswith((":negative", ":lock"))
        ]


# ══════════════════════════════════════════════════════════════════════
#   A fake Airtable that evaluates the formula it is sent
# ══════════════════════════════════════════════════════════════════════


def _airtable_text(value: Any) -> str:
    """`{F} & ''`: arrays render comma-joined, blanks as ''."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(_airtable_text(v) for v in value if v is not None)
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def _ascii_lower(text: str) -> str:
    return "".join(ch.lower() if ord(ch) < 128 else ch for ch in text)


def _split_args(inner: str) -> list[str]:
    args, cur, depth, i, in_quote = [], [], 0, 0, False
    while i < len(inner):
        ch = inner[i]
        if in_quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < len(inner):
                cur.append(inner[i + 1])
                i += 2
                continue
            if ch == "'":
                in_quote = False
        elif ch == "'":
            in_quote = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        args.append("".join(cur).strip())
    return args


_LIT = r"'((?:[^'\\]|\\.)*)'"
_PROGRAM_FIND = re.compile(
    rf"^FIND\({_LIT}, (?:LOWER\(\{{([^{{}}]+)\}} & ''\)|\(\{{([^{{}}]+)\}} & ''\))\) > 0$", re.S
)
_EMAIL_FIND = re.compile(rf"^FIND\({_LIT}, ',' & .*\{{([^{{}}]+)\}}.*& ','\) > 0$", re.S)


def _unescape(literal: str) -> str:
    return re.sub(r"\\(.)", r"\1", literal)


def evaluate_formula(
    formula: str, fields: dict[str, Any], *, lower: Callable[[str], str] = str.lower
) -> bool:
    """Evaluates the subset of Airtable's formula language the widget sends:
    OR/AND, the program clause's two FIND shapes and the email clause (by its
    exact Python port). Anything else fails the test loudly."""
    expr = formula.strip()
    for name in ("OR(", "AND("):
        if expr.startswith(name) and expr.endswith(")"):
            values = [
                evaluate_formula(arg, fields, lower=lower)
                for arg in _split_args(expr[len(name):-1])
            ]
            return any(values) if name == "OR(" else all(values)
    match = _PROGRAM_FIND.match(expr)
    if match:
        needle = _unescape(match.group(1))
        if match.group(2) is not None:
            return needle in lower(_airtable_text(fields.get(match.group(2))))
        return needle in _airtable_text(fields.get(match.group(3)))
    match = _EMAIL_FIND.match(expr)
    if match:
        address = _unescape(match.group(1)).strip(",")
        return ap.personalize_match(fields.get(match.group(2)), address)
    raise AssertionError(f"formula piece the fake can't evaluate: {expr!r}")


def make_formula_api(records: list[dict], call_log: list | None = None):
    """Like `make_fake_api_class`, but the `formula` option is evaluated, so
    the coarse clause really narrows what is fetched."""

    base_cls = make_fake_api_class([])

    class _FormulaApi(base_cls):  # type: ignore[misc, valid-type]
        def request(self, method, url, fallback=None, options=None):
            if call_log is not None:
                call_log.append(dict(options or {}))
            options = options or {}
            formula = options.get("formula")
            matching = [
                r for r in records
                if not formula or evaluate_formula(formula, r.get("fields", {}))
            ]
            page_size = options.get("page_size", options.get("max_records", 100))
            start = int(options.get("offset") or 0)
            page = matching[start : start + page_size]
            fields_filter = options.get("fields")
            out = []
            for r in page:
                f = dict(r.get("fields", {}))
                if fields_filter:
                    f = {k: v for k, v in f.items() if k in fields_filter}
                out.append({"id": r["id"], "fields": f})
            next_offset = str(start + page_size) if start + page_size < len(matching) else None
            return {"records": out, "offset": next_offset}

        def base(self, base_id):
            raise RequestException("PAT lacks schema.bases:read scope")

    return _FormulaApi


def _row_ids(rows: list[dict]) -> frozenset[str]:
    return frozenset(r["id"] for r in rows)


# ══════════════════════════════════════════════════════════════════════
#   RowFilter
# ══════════════════════════════════════════════════════════════════════


class RowFilterTests(unittest.TestCase):
    ROWS = [dict(id=r["id"], **r["fields"]) for r in RECORDS]

    def _rf(self, personalize=False, email="a@example.com", program=None) -> RowFilter:
        return RowFilter.build(
            personalize_enabled=personalize,
            personalize_column="Owner",
            caller_email=email,
            program_filter=program,
        )

    def test_scenarios(self) -> None:
        for name, personalize, email, program, expected in SCENARIOS:
            with self.subTest(name):
                rf = self._rf(personalize, email, program)
                if expected is None:
                    self.assertTrue(rf.blocked())
                    self.assertEqual(rf.apply(self.ROWS), [])
                else:
                    self.assertFalse(rf.blocked())
                    self.assertEqual(_row_ids(rf.apply(self.ROWS)), expected)

    def test_email_half_is_unchanged(self) -> None:
        # Part A: the email logic is exactly resolve_personalize_gate +
        # personalize_match, for every email/column shape.
        for enabled in (False, True):
            for column in (None, "", "Owner", "Missing"):
                for email in ("", "a@example.com", "A@EXAMPLE.COM "):
                    rf = RowFilter.build(
                        personalize_enabled=enabled, personalize_column=column, caller_email=email
                    )
                    gate = ap.resolve_personalize_gate(
                        personalize_enabled=enabled, personalize_column=column, email=email
                    )
                    self.assertEqual(rf.blocked(), gate)
                    if not gate:
                        expected = (
                            [r for r in self.ROWS if ap.personalize_match(r.get(column), email)]
                            if enabled
                            else self.ROWS
                        )
                        self.assertEqual(rf.apply(self.ROWS), expected)

    def test_disabled_program_filter_is_ignored(self) -> None:
        rf = self._rf(program=ProgramFilter(enabled=False, column="", access=None))
        self.assertFalse(rf.blocked())
        self.assertIsNone(rf.program_cache_column)
        self.assertEqual(rf.apply(self.ROWS), self.ROWS)

    def test_from_config(self) -> None:
        self.assertIsNone(ProgramFilter.from_config({}, AI))
        self.assertIsNone(ProgramFilter.from_config({"programFilterEnabled": False,
                                                     "programFilterColumn": "Program"}, AI))
        pf = ProgramFilter.from_config({"programFilterEnabled": True,
                                        "programFilterColumn": "Program"}, AI)
        self.assertEqual(pf, ProgramFilter(enabled=True, column="Program", access=AI))

    def test_fetch_columns(self) -> None:
        self.assertIsNone(self._rf(program=_pf(AI)).fetch_columns(None))
        self.assertEqual(self._rf(program=_pf(AI)).fetch_columns(["Name"]), ["Name", "Program"])
        self.assertEqual(self._rf(program=_pf(AI)).fetch_columns(["Program"]), ["Program"])
        # All Scopes: no Python check, but the field is still named, so a
        # renamed or deleted field blocks All Scopes holders too (owner
        # decision A, PF-3 review).
        self.assertEqual(self._rf(program=_pf(ALL)).fetch_columns(["Name"]), ["Name", "Program"])

    def test_program_cache_column(self) -> None:
        self.assertIsNone(program_cache_column(False, "Program"))
        self.assertIsNone(program_cache_column(True, "  "))
        self.assertEqual(program_cache_column(True, " Program "), "Program")
        # Viewer independent: All Scopes and a restricted viewer share it.
        self.assertEqual(self._rf(program=_pf(ALL)).program_cache_column, "Program")
        self.assertEqual(self._rf(program=_pf(NONE)).program_cache_column, "Program")


# ══════════════════════════════════════════════════════════════════════
#   Cached paths (§4.4)
# ══════════════════════════════════════════════════════════════════════


class _ServiceBase(unittest.IsolatedAsyncioTestCase):
    def _env(self, *, cache_enabled: bool = True, records=None, formula_api: bool = False):
        log: list = []
        cache = _SpyCache(enabled=cache_enabled)
        api_cls = (make_formula_api if formula_api else make_fake_api_class)(
            RECORDS if records is None else records, log
        )
        api_patch = mock.patch("app.services.airtable_service.Api", api_cls)
        cache_patch = mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=cache
        )
        api_patch.start()
        cache_patch.start()
        self.addCleanup(api_patch.stop)
        self.addCleanup(cache_patch.stop)
        return AirtableService(_settings()), cache, log

    @staticmethod
    def _common(personalize: bool, email: str, program: ProgramFilter | None) -> dict:
        return dict(
            url=FAKE_URL,
            api_key="pat",
            caller_email=email,
            filters=None,
            personalize_enabled=personalize,
            personalize_column="Owner",
            program_filter=program,
        )


async def _path_rows(service, link, kw, cache):
    resp = await service.fetch_widget_rows_cached(link=link, selected_columns=None, **kw)
    return resp.personalize_blocked, _row_ids(resp.rows)


async def _path_full(service, link, kw, cache):
    resp = await service.fetch_widget_full_rows_cached(link=link, selected_columns=None, **kw)
    return resp.personalize_blocked, _row_ids(resp.rows)


async def _path_metric(service, link, kw, cache):
    resp = await service.fetch_widget_metric_cached(link=link, aggregation="count", **kw)
    if resp.personalize_blocked:
        return True, frozenset()
    # A Count is a number: compare it with the expected row count through a
    # set of that size (the scenario check compares sizes for this path).
    return False, resp.value


async def _path_chart(service, link, kw, cache):
    resp = await service.fetch_widget_chart_cached(
        link=link, group_field="Name", aggregation="count", **kw
    )
    return resp.personalize_blocked, frozenset(ID_OF[g.label] for g in resp.groups)


async def _path_drilldown(service, link, kw, cache):
    resp = await service.fetch_widget_drilldown_cached(
        widget_type=AIRTABLE_METRIC_WIDGET_TYPE,
        link=link,
        title_field="Name",
        detail_fields=[],
        aggregation="count",
        **kw,
    )
    return resp.personalize_blocked, frozenset(r.id for r in resp.rows)


async def _path_preview_chart_cached(service, link, kw, cache):
    # Warm the chart's shared entry first: the preview's cached branch is
    # read-only (allow_warm=False).
    await service.fetch_widget_chart_cached(
        link=link, group_field="Name", aggregation="count",
        **{**kw, "program_filter": None, "personalize_enabled": False},
    )
    # Only what the PREVIEW itself reads counts for the "blocked never reads
    # the cache" check; the warmed entry stays (that is the point).
    cache.gets.clear()
    cache.prewarmed = True
    resp = await service.preview_widget_chart(
        link=link, group_field="Name", aggregation="count", **kw
    )
    if not resp.personalize_blocked:
        assert resp.partial is False, "preview should have been served from the cache"
    return resp.personalize_blocked, frozenset(ID_OF[g.label] for g in resp.groups)


CACHED_PATHS = {
    "rows": _path_rows,
    "full rows": _path_full,
    "metric": _path_metric,
    "chart": _path_chart,
    "drilldown": _path_drilldown,
    "chart preview (cached branch)": _path_preview_chart_cached,
}


class CachedPathScenarioTests(_ServiceBase):
    async def test_every_cached_path_under_every_scenario(self) -> None:
        for path_name, path in CACHED_PATHS.items():
            for name, personalize, email, program, expected in SCENARIOS:
                with self.subTest(path=path_name, scenario=name):
                    service, cache, _log = self._env()
                    blocked, got = await path(
                        service, f"pf3-{path_name}", self._common(personalize, email, program),
                        cache,
                    )
                    if expected is None:
                        self.assertTrue(blocked)
                        self.assertEqual(cache.gets, [], "a blocked request read the cache")
                        if not getattr(cache, "prewarmed", False):
                            self.assertEqual(cache.store, {})
                        continue
                    self.assertFalse(blocked)
                    if path_name == "metric":
                        self.assertEqual(got, len(expected))
                    else:
                        self.assertEqual(got, expected)


class CachedPathPropertyTests(_ServiceBase):
    async def test_two_viewers_share_one_cached_entry_and_get_different_rows(self) -> None:
        service, cache, log = self._env()
        kw = dict(link="pf3-shared", selected_columns=["Name"])
        ai = await service.fetch_widget_rows_cached(**kw, **self._common(False, "x@e.com", _pf(AI)))
        bio = await service.fetch_widget_rows_cached(**kw, **self._common(False, "y@e.com", _pf(BIO)))
        admin = await service.fetch_widget_rows_cached(**kw, **self._common(False, "z@e.com", _pf(ALL)))
        self.assertEqual(len(log), 1, "the second and third viewers re-walked Airtable")
        self.assertEqual(len(cache.row_keys()), 1)
        self.assertEqual(_row_ids(ai.rows), {"r0", "r1"})
        self.assertEqual(_row_ids(bio.rows), {"r1", "r2"})
        self.assertEqual(_row_ids(admin.rows), ALL_IDS)

    async def test_metric_chart_and_drilldown_share_entries_across_viewers(self) -> None:
        service, cache, log = self._env()
        for access, expected in ((AI, 2), (BIO, 2), (NONE, 0), (ALL, 6)):
            resp = await service.fetch_widget_metric_cached(
                link="pf3-metric-shared", aggregation="count",
                **self._common(False, "x@e.com", _pf(access)),
            )
            self.assertEqual(resp.value, expected)
        self.assertEqual(len(log), 1)

    async def test_program_column_is_fetched_but_never_returned_unless_selected(self) -> None:
        service, cache, log = self._env()
        kw = self._common(False, "x@e.com", _pf(AI))
        rows = await service.fetch_widget_rows_cached(link="pf3-proj", selected_columns=["Name"], **kw)
        full = await service.fetch_widget_full_rows_cached(link="pf3-proj", selected_columns=["Name"], **kw)
        self.assertIn("Program", log[0]["fields"], "the walk must fetch the program field")
        for resp in (rows, full):
            self.assertEqual(resp.fields, ["Name"])
            self.assertEqual(_row_ids(resp.rows), {"r0", "r1"})
            for row in resp.rows:
                self.assertEqual(set(row), {"id", "Name"})
        # Selected by the admin: returned.
        service, cache, log = self._env()
        shown = await service.fetch_widget_rows_cached(
            link="pf3-proj2", selected_columns=["Name", "Program"], **kw
        )
        self.assertTrue(all("Program" in row for row in shown.rows))
        # Drill-down projects to its own fields only.
        service, cache, log = self._env()
        drill = await service.fetch_widget_drilldown_cached(
            widget_type=AIRTABLE_METRIC_WIDGET_TYPE, link="pf3-drill", title_field="Name",
            detail_fields=["Amount"], aggregation="count", **kw,
        )
        for row in drill.rows:
            self.assertNotIn("Program", row.fields)

    async def test_all_scopes_needs_no_program_column_but_shares_the_key(self) -> None:
        service, cache, log = self._env()
        await service.fetch_widget_rows_cached(
            link="pf3-key", selected_columns=["Name"], **self._common(False, "a@e.com", _pf(ALL))
        )
        await service.fetch_widget_rows_cached(
            link="pf3-key", selected_columns=["Name"], **self._common(False, "a@e.com", _pf(AI))
        )
        self.assertEqual(len(log), 1)
        self.assertIn("Program", log[0]["fields"])

    async def test_metric_aggregates_agree_with_drilldown(self) -> None:
        for personalize, email, program in (
            (False, "a@example.com", _pf(AI)),
            (True, "a@example.com", _pf(BIO)),
            (True, "a@example.com", _pf(ALL)),
        ):
            with self.subTest(email=email, program=program.access):
                service, cache, log = self._env()
                kw = self._common(personalize, email, program)
                count = await service.fetch_widget_metric_cached(
                    link="pf3-agree", aggregation="count", **kw
                )
                total = await service.fetch_widget_metric_cached(
                    link="pf3-agree", aggregation="sum", sum_field="Amount", **kw
                )
                drill = await service.fetch_widget_drilldown_cached(
                    widget_type=AIRTABLE_METRIC_WIDGET_TYPE, link="pf3-agree",
                    title_field="Name", detail_fields=[], aggregation="sum",
                    sum_field="Amount", **kw,
                )
                self.assertEqual(count.value, drill.total_rows)
                self.assertEqual(total.value, sum(r.fields["Amount"] for r in drill.rows))

    async def test_chart_groups_and_other_agree_with_drilldown(self) -> None:
        service, cache, log = self._env()
        kw = self._common(False, "a@example.com", _pf(_access("AI", "Bio", "Climate")))
        chart = await service.fetch_widget_chart_cached(
            link="pf3-chart-agree", group_field="Owner", aggregation="count", max_groups=1, **kw
        )
        # AI/Bio/Climate reach r0, r1, r2, r4 (not r3: empty; not r5: "AI Lab").
        self.assertEqual(sum(g.value for g in chart.groups), 4)
        for group in chart.groups:
            drill = await service.fetch_widget_drilldown_cached(
                widget_type=AIRTABLE_CHART_WIDGET_TYPE, link="pf3-chart-agree",
                title_field="Name", detail_fields=[], aggregation="count",
                group_field="Owner", max_groups=1,
                group=None if group.is_other else group.label, other=group.is_other, **kw,
            )
            self.assertEqual(drill.total_rows, group.value, group.label)
        self.assertEqual(len(log), 1)


# ══════════════════════════════════════════════════════════════════════
#   Live path (§4.5)
# ══════════════════════════════════════════════════════════════════════


class LivePathTests(_ServiceBase):
    async def _live_rows(self, program, *, personalize=False, email="a@example.com",
                         selected=None, records=None):
        service, cache, log = self._env(cache_enabled=False, records=records, formula_api=True)
        resp = await service.fetch_widget_rows_cached(
            link="pf3-live", selected_columns=selected,
            **self._common(personalize, email, program),
        )
        return resp, log

    async def test_program_filter_on_the_live_path(self) -> None:
        resp, log = await self._live_rows(_pf(AI))
        self.assertEqual(_row_ids(resp.rows), {"r0", "r1"})
        self.assertEqual(len(log), 1)
        self.assertIn("FIND('ai', LOWER({Program} & ''))", log[0]["formula"])

    async def test_python_removes_what_the_clause_over_fetches(self) -> None:
        # "AI Lab" contains the word "ai", so the coarse clause lets it
        # through; program_match rejects it.
        service, cache, log = self._env(cache_enabled=False, formula_api=True)
        clause = program_coarse_clause("Program", AI.names)
        fetched = {r["id"] for r in RECORDS if evaluate_formula(clause, r["fields"])}
        self.assertIn("r5", fetched)
        resp = await service.fetch_widget_rows_cached(
            link="pf3-live", selected_columns=None, **self._common(False, "a@e.com", _pf(AI))
        )
        self.assertNotIn("r5", _row_ids(resp.rows))

    async def test_both_filters_on_the_live_path(self) -> None:
        resp, log = await self._live_rows(_pf(AI), personalize=True)
        self.assertEqual(_row_ids(resp.rows), {"r0"})
        formula = log[0]["formula"]
        self.assertTrue(formula.startswith("AND("))
        self.assertIn("{Owner}", formula)
        self.assertIn("{Program}", formula)

    async def test_no_programs_makes_no_airtable_call(self) -> None:
        resp, log = await self._live_rows(_pf(NONE))
        self.assertEqual(resp.rows, [])
        self.assertFalse(resp.personalize_blocked)
        self.assertIsNone(resp.next_cursor)
        self.assertEqual(log, [])

    async def test_all_scopes_gets_no_clause_and_no_python_filter(self) -> None:
        resp, log = await self._live_rows(_pf(ALL))
        self.assertEqual(_row_ids(resp.rows), ALL_IDS)
        self.assertNotIn("formula", log[0])
        resp, log = await self._live_rows(_pf(ALL), personalize=True)
        self.assertEqual(_row_ids(resp.rows), {"r0", "r2", "r3", "r5"})
        self.assertNotIn("{Program}", log[0]["formula"])

    async def test_program_column_is_fetched_and_stripped(self) -> None:
        resp, log = await self._live_rows(_pf(AI), selected=["Name"])
        self.assertEqual(log[0]["fields"], ["Name", "Program"])
        self.assertEqual(resp.fields, ["Name"])
        for row in resp.rows:
            self.assertEqual(set(row), {"id", "Name"})
        resp, log = await self._live_rows(_pf(AI), selected=["Name", "Program"])
        self.assertEqual(log[0]["fields"], ["Name", "Program"])
        self.assertTrue(all("Program" in row for row in resp.rows))

    async def test_blocked_on_the_live_path(self) -> None:
        for program in (_pf(AI, column=""), _pf(ALL, column=" "), _pf(None), _pf(AI, column="Bad}Name")):
            with self.subTest(column=program.column, access=program.access):
                resp, log = await self._live_rows(program)
                self.assertTrue(resp.personalize_blocked)
                self.assertEqual(resp.rows, [])
                self.assertEqual(log, [])

    async def test_empty_filtered_page_follows_the_next_offset(self) -> None:
        # 150 rows, only #120 names AI, and the clause can't narrow (every
        # cell holds the word "ai" via "AI Lab"): page 1 filters to empty, so
        # page 2 is read and its row returned.
        records = [_rec(f"x{i:03d}", Name=f"N{i}", Program="AI Lab") for i in range(150)]
        records[120] = _rec("x120", Name="N120", Program="AI")
        resp, log = await self._live_rows(_pf(AI), records=records)
        self.assertEqual(_row_ids(resp.rows), {"x120"})
        self.assertEqual(len(log), 2)
        self.assertIsNone(resp.next_cursor)

    async def test_short_page_keeps_its_next_cursor(self) -> None:
        records = [_rec(f"x{i:03d}", Name=f"N{i}", Program="AI" if i in (3, 140) else "AI Lab")
                   for i in range(150)]
        resp, log = await self._live_rows(_pf(AI), records=records)
        self.assertEqual(_row_ids(resp.rows), {"x003"})
        self.assertEqual(resp.next_cursor, "100")
        self.assertEqual(len(log), 1)

    async def test_live_fallback_on_an_oversized_table(self) -> None:
        log: list = []
        cache = _SpyCache()
        with mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, log)
        ), mock.patch("app.services.airtable_service.get_cache_service", return_value=cache):
            service = AirtableService(_settings(AIRTABLE_CACHE_MAX_ROWS=2))
            resp = await service.fetch_widget_rows_cached(
                link="pf3-oversized", selected_columns=["Name"],
                **self._common(False, "a@e.com", _pf(BIO)),
            )
        self.assertEqual(_row_ids(resp.rows), {"r1", "r2"})
        self.assertTrue(all(set(r) == {"id", "Name"} for r in resp.rows))

    async def test_editor_table_preview(self) -> None:
        service, cache, log = self._env(formula_api=True)
        resp = await service.preview_widget_config(
            url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            selected_columns=["Name"], personalize_enabled=False, personalize_column=None,
            program_filter=_pf(BIO),
        )
        self.assertEqual(_row_ids(resp.rows), {"r1", "r2"})
        self.assertEqual(resp.unpersonalized_row_count, 6)
        self.assertEqual(resp.fields, ["Name"])
        self.assertTrue(all(set(r) == {"id", "Name"} for r in resp.rows))
        self.assertFalse(resp.personalize_blocked)

        # Both filters, AND.
        service, cache, log = self._env(formula_api=True)
        resp = await service.preview_widget_config(
            url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            personalize_enabled=True, personalize_column="Owner", program_filter=_pf(BIO),
        )
        self.assertEqual(_row_ids(resp.rows), {"r2"})

        # No programs: no rows and no second read.
        service, cache, log = self._env(formula_api=True)
        resp = await service.preview_widget_config(
            url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            program_filter=_pf(NONE),
        )
        self.assertEqual(resp.rows, [])
        self.assertEqual(resp.unpersonalized_row_count, 6)
        self.assertEqual(len(log), 1)

        # Blocked (A3).
        for program in (_pf(ALL, column=""), _pf(AI, column="{x")):
            service, cache, log = self._env(formula_api=True)
            resp = await service.preview_widget_config(
                url=FAKE_URL, api_key="pat", caller_email="a@example.com", program_filter=program,
            )
            self.assertTrue(resp.personalize_blocked)
            self.assertEqual(resp.rows, [])

    async def test_chart_preview_live_branch(self) -> None:
        service, cache, log = self._env(formula_api=True)
        resp = await service.preview_widget_chart(
            link=None, url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            group_field="Name", aggregation="count", program_filter=_pf(AI),
        )
        self.assertTrue(resp.partial)
        self.assertEqual({g.label for g in resp.groups}, {"Alpha", "Bravo"})
        self.assertIn("{Program}", log[0]["formula"])

        service, cache, log = self._env(formula_api=True)
        resp = await service.preview_widget_chart(
            link=None, url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            group_field="Name", aggregation="count", program_filter=_pf(NONE),
        )
        self.assertEqual(resp.groups, [])
        # No rows read; only the editor preview's one-record field check.
        self.assertEqual(log, [{"fields": ["Program"], "max_records": 1, "page_size": 1}])

        service, cache, log = self._env(formula_api=True)
        resp = await service.preview_widget_chart(
            link=None, url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            group_field="Name", aggregation="count", program_filter=_pf(AI, column="a}b"),
        )
        self.assertTrue(resp.personalize_blocked)
        self.assertEqual(log, [])


def make_rejecting_api(records: list[dict], call_log: list, *, reject: Callable[[str], bool]):
    """A formula-evaluating fake that answers 422 (like Airtable's
    INVALID_FILTER_BY_FORMULA) for any formula `reject` flags."""
    from requests.exceptions import HTTPError

    base_cls = make_formula_api(records, call_log)

    class _RejectingApi(base_cls):  # type: ignore[misc, valid-type]
        def request(self, method, url, fallback=None, options=None):
            formula = (options or {}).get("formula") or ""
            if reject(formula):
                call_log.append({**(options or {}), "rejected": True})
                raise HTTPError("422 INVALID_FILTER_BY_FORMULA",
                                response=SimpleNamespace(status_code=422))
            return super().request(method, url, fallback=fallback, options=options)

    return _RejectingApi


class ProgramClauseFallbackTests(_ServiceBase):
    """If Airtable rejects the coarse clause, the live paths retry once
    without it and Python still decides: same rows, just less narrowed."""

    def _patch(self, reject):
        log: list = []
        api = mock.patch("app.services.airtable_service.Api",
                         make_rejecting_api(RECORDS, log, reject=reject))
        cache = mock.patch("app.services.airtable_service.get_cache_service",
                           return_value=_SpyCache(enabled=False))
        api.start()
        cache.start()
        self.addCleanup(api.stop)
        self.addCleanup(cache.stop)
        return AirtableService(_settings()), log

    async def test_rejected_clause_falls_back_on_every_live_path(self) -> None:
        def clause(formula: str) -> bool:
            return "{Program}" in formula

        service, log = self._patch(clause)
        rows = await service.fetch_widget_rows_cached(
            link="pf3-fb", selected_columns=["Name"],
            **self._common(True, "a@example.com", _pf(_access("AI", "Bio"))),
        )
        self.assertEqual(_row_ids(rows.rows), {"r0", "r2"})
        self.assertTrue(log[0].get("rejected"))
        # The 422 first asks whether the program field still exists (it does)...
        self.assertEqual(log[1], {"fields": ["Program"], "max_records": 1, "page_size": 1})
        # ...then retries without the clause.
        self.assertNotIn("{Program}", log[2]["formula"])
        self.assertIn("{Owner}", log[2]["formula"], "the email clause must survive the retry")
        self.assertTrue(all(set(r) == {"id", "Name"} for r in rows.rows))

        service, log = self._patch(clause)
        preview = await service.preview_widget_config(
            url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            program_filter=_pf(BIO),
        )
        self.assertEqual(_row_ids(preview.rows), {"r1", "r2"})

        service, log = self._patch(clause)
        chart = await service.preview_widget_chart(
            link=None, url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            group_field="Name", aggregation="count", program_filter=_pf(AI),
        )
        self.assertEqual({g.label for g in chart.groups}, {"Alpha", "Bravo"})

    async def test_a_422_the_clause_did_not_cause_still_errors(self) -> None:
        from app.helpers.exceptions import AirtableError

        service, log = self._patch(lambda formula: "{Owner}" in formula)
        with self.assertRaises(AirtableError):
            await service.fetch_widget_rows_cached(
                link="pf3-fb2", selected_columns=None,
                **self._common(True, "a@example.com", _pf(AI)),
            )
        service, log = self._patch(lambda formula: "{Owner}" in formula)
        with self.assertRaises(AirtableError):
            await service.fetch_widget_rows_cached(
                link="pf3-fb3", selected_columns=None,
                **self._common(True, "a@example.com", None),
            )
        self.assertEqual(len(log), 1, "no program clause: no retry")


# ══════════════════════════════════════════════════════════════════════
#   Program field renamed or deleted in Airtable (PF-3 review, owner
#   decision A): blocked for everyone with PROGRAM_FIELD_MISSING
# ══════════════════════════════════════════════════════════════════════

PROBE = {"fields": ["Program"], "max_records": 1, "page_size": 1}


def _probed(log: list) -> bool:
    """The one-record field check ran (answered or rejected)."""
    return any({k: v for k, v in entry.items() if k != "rejected"} == PROBE for entry in log)

# The table after "Program" was renamed to "Program Area".
RENAMED = [
    {"id": r["id"], "fields": {("Program Area" if k == "Program" else k): v
                               for k, v in r["fields"].items()}}
    for r in RECORDS
]


def _airtable_422(kind: str, message: str):
    from requests.exceptions import HTTPError

    body = {"error": {"type": kind, "message": message}}
    return HTTPError(
        f"422 Client Error: {kind}",
        response=SimpleNamespace(status_code=422, json=lambda: body),
    )


def make_missing_field_api(records: list[dict], call_log: list, *, missing: str = "Program",
                           probe_status: int | None = None):
    """A formula-evaluating fake for a table that has NO field `missing`:
    naming it in `fields` answers 422 UNKNOWN_FIELD_NAME, referencing it in
    the formula answers 422 INVALID_FILTER_BY_FORMULA, as Airtable does.
    `probe_status` makes the one-record field check fail with that status
    instead (an inconclusive check)."""
    from requests.exceptions import HTTPError

    base_cls = make_formula_api(records, call_log)

    class _MissingFieldApi(base_cls):  # type: ignore[misc, valid-type]
        def request(self, method, url, fallback=None, options=None):
            options = options or {}
            if probe_status is not None and options.get("max_records") == 1:
                call_log.append({**options, "rejected": probe_status})
                raise HTTPError(f"{probe_status}", response=SimpleNamespace(status_code=probe_status))
            if missing in (options.get("fields") or []):
                call_log.append({**options, "rejected": True})
                raise _airtable_422("UNKNOWN_FIELD_NAME", f'Unknown field name: "{missing}"')
            if "{" + missing + "}" in (options.get("formula") or ""):
                call_log.append({**options, "rejected": True})
                raise _airtable_422("INVALID_FILTER_BY_FORMULA", f"Unknown field names: {missing.lower()}")
            return super().request(method, url, fallback=fallback, options=options)

    return _MissingFieldApi


class ProgramFieldMissingTests(_ServiceBase):
    """The saved program field no longer exists in the table: every row path
    answers blocked with `blocked_reason=PROGRAM_FIELD_MISSING`, for every
    viewer (restricted, All Scopes, no programs), with or without selected
    columns, cached or live. Replaces plan §2 "Related case"."""

    def _missing_env(self, *, cache_enabled: bool = True, records=None, **api_kw):
        log: list = []
        cache = _SpyCache(enabled=cache_enabled)
        api = mock.patch(
            "app.services.airtable_service.Api",
            make_missing_field_api(RENAMED if records is None else records, log, **api_kw),
        )
        patch_cache = mock.patch("app.services.airtable_service.get_cache_service", return_value=cache)
        api.start()
        patch_cache.start()
        self.addCleanup(api.stop)
        self.addCleanup(patch_cache.stop)
        return AirtableService(_settings()), cache, log

    def _assert_missing(self, resp) -> None:
        self.assertTrue(resp.personalize_blocked)
        self.assertEqual(resp.blocked_reason, arf.PROGRAM_FIELD_MISSING)

    async def test_every_cached_path_blocks_every_viewer(self) -> None:
        def paths(selected):
            return {
                "rows": lambda s, kw: s.fetch_widget_rows_cached(
                    link="pf3-gone", selected_columns=selected, **kw),
                "full rows": lambda s, kw: s.fetch_widget_full_rows_cached(
                    link="pf3-gone", selected_columns=selected, **kw),
                "metric": lambda s, kw: s.fetch_widget_metric_cached(
                    link="pf3-gone", aggregation="count", **kw),
                "chart": lambda s, kw: s.fetch_widget_chart_cached(
                    link="pf3-gone", group_field="Name", aggregation="count", **kw),
                "drilldown": lambda s, kw: s.fetch_widget_drilldown_cached(
                    widget_type=AIRTABLE_METRIC_WIDGET_TYPE, link="pf3-gone",
                    title_field="Name", detail_fields=[], aggregation="count", **kw),
            }

        for selected in (None, ["Name"]):
            for path_name, read in paths(selected).items():
                for access in (AI, ALL, NONE):
                    with self.subTest(selected=selected, path=path_name, access=access):
                        service, cache, log = self._missing_env()
                        resp = await read(service, self._common(False, "a@e.com", _pf(access)))
                        if path_name == "full rows" and selected:
                            # The full view needs the cache; with the walk
                            # failing it is unavailable and the widget falls
                            # back to /rows, which is blocked (above).
                            self.assertFalse(resp.available)
                            continue
                        self._assert_missing(resp)
                        self.assertEqual(getattr(resp, "rows", []), [])

    async def test_chart_preview_cached_branch(self) -> None:
        service, cache, log = self._missing_env()
        await service.fetch_widget_chart_cached(
            link="pf3-gone", group_field="Name", aggregation="count",
            **self._common(False, "a@e.com", None),
        )
        resp = await service.preview_widget_chart(
            link="pf3-gone", group_field="Name", aggregation="count",
            **self._common(False, "a@e.com", _pf(ALL)),
        )
        self._assert_missing(resp)
        self.assertFalse(resp.partial)

    async def test_live_path_blocks_restricted_and_all_scopes(self) -> None:
        for selected in (None, ["Name"]):
            for access in (AI, ALL):
                with self.subTest(selected=selected, access=access):
                    service, cache, log = self._missing_env(cache_enabled=False)
                    resp = await service.fetch_widget_rows_cached(
                        link="pf3-gone-live", selected_columns=selected,
                        **self._common(False, "a@e.com", _pf(access)),
                    )
                    self._assert_missing(resp)
                    self.assertEqual(resp.rows, [])
                    self.assertTrue(_probed(log))

    async def test_missing_status_is_remembered(self) -> None:
        service, cache, log = self._missing_env()
        first = await service.fetch_widget_rows_cached(
            link="pf3-gone", selected_columns=["Name"], **self._common(False, "a@e.com", _pf(AI))
        )
        self._assert_missing(first)
        calls = len(log)
        # Another viewer, including one with no programs: blocked too, and
        # Airtable is not asked again.
        for access in (ALL, NONE):
            again = await service.fetch_widget_rows_cached(
                link="pf3-gone", selected_columns=["Name"],
                **self._common(False, "a@e.com", _pf(access)),
            )
            self._assert_missing(again)
        self.assertEqual(len(log), calls)

    async def test_the_warmer_records_it_before_anyone_reads(self) -> None:
        service, cache, log = self._missing_env()
        outcome = await service.warm_widget_cache(
            widget_type=AIRTABLE_WIDGET_TYPE, link="pf3-gone", url=FAKE_URL, api_key="pat",
            selected_columns=["Name"], filters=None, personalize_enabled=False,
            # The reader's stored personalize column (`_common`), so both
            # build the same key.
            personalize_column="Owner", program_filter_enabled=True,
            program_filter_column="Program",
        )
        self.assertEqual(outcome, "walk_failed")
        self.assertTrue(_probed(log))
        calls = len(log)
        resp = await service.fetch_widget_rows_cached(
            link="pf3-gone", selected_columns=["Name"], **self._common(False, "a@e.com", _pf(NONE))
        )
        self._assert_missing(resp)
        self.assertEqual(len(log), calls)

    async def test_editor_previews_block_but_keep_the_columns(self) -> None:
        for selected in (None, ["Name"]):
            for access in (AI, ALL):
                with self.subTest(selected=selected, access=access):
                    service, cache, log = self._missing_env()
                    resp = await service.preview_widget_config(
                        url=FAKE_URL, api_key="pat", caller_email="a@example.com",
                        selected_columns=selected, personalize_enabled=False,
                        personalize_column=None, program_filter=_pf(access),
                    )
                    self._assert_missing(resp)
                    self.assertEqual(resp.rows, [])
                    self.assertEqual(resp.unpersonalized_row_count, 6)
                    if selected:
                        self.assertEqual(resp.fields, ["Name"])
                    else:
                        # The renamed field is offered, so it can be picked again.
                        self.assertIn("Program Area", resp.fields)

        for access in (AI, ALL, NONE):
            with self.subTest(chart_preview=True, access=access):
                service, cache, log = self._missing_env()
                resp = await service.preview_widget_chart(
                    link=None, url=FAKE_URL, api_key="pat", caller_email="a@example.com",
                    group_field="Name", aggregation="count", program_filter=_pf(access),
                )
                self._assert_missing(resp)
                self.assertTrue(resp.partial)

    async def test_a_field_empty_in_every_row_is_not_missing(self) -> None:
        # The field exists but no row has a value: Airtable leaves it out of
        # every record, so only the field check can tell, and it says "exists".
        empty = [{"id": r["id"], "fields": {k: v for k, v in r["fields"].items() if k != "Program"}}
                 for r in RECORDS]
        service, cache, log = self._env(records=empty)
        restricted = await service.fetch_widget_rows_cached(
            link="pf3-empty", selected_columns=None, **self._common(False, "a@e.com", _pf(AI))
        )
        self.assertFalse(restricted.personalize_blocked)
        self.assertIsNone(restricted.blocked_reason)
        self.assertEqual(restricted.rows, [])
        self.assertEqual(log.count(PROBE), 1)
        everyone = await service.fetch_widget_rows_cached(
            link="pf3-empty", selected_columns=None, **self._common(False, "a@e.com", _pf(ALL))
        )
        self.assertEqual(_row_ids(everyone.rows), ALL_IDS)
        self.assertEqual(log.count(PROBE), 1, "the answer is remembered")

    async def test_an_inconclusive_check_does_not_block(self) -> None:
        empty = [{"id": r["id"], "fields": {k: v for k, v in r["fields"].items() if k != "Program"}}
                 for r in RECORDS]
        service, cache, log = self._missing_env(records=empty, missing="Nope", probe_status=503)
        resp = await service.fetch_widget_rows_cached(
            link="pf3-flaky", selected_columns=None, **self._common(False, "a@e.com", _pf(ALL))
        )
        self.assertFalse(resp.personalize_blocked)
        self.assertEqual(_row_ids(resp.rows), ALL_IDS)

    async def test_filter_off_never_checks_the_field(self) -> None:
        service, cache, log = self._missing_env()
        resp = await service.fetch_widget_rows_cached(
            link="pf3-off", selected_columns=["Name"], **self._common(False, "a@e.com", None)
        )
        self.assertFalse(resp.personalize_blocked)
        self.assertEqual(len(resp.rows), 6)
        self.assertFalse(_probed(log))


# ══════════════════════════════════════════════════════════════════════
#   Coarse clause (§4.5): never drops a true match
# ══════════════════════════════════════════════════════════════════════


_INVISIBLES = ["​", "⁠", "﻿", "­"]
_SPACES = [" ", "  ", " ", "\t", " ", "   "]
_SEPARATORS = [",", ";", "|", "\n", "\r\n", " ", " , ", ";  "]
_BULLETS = ["", "- ", "* ", "• ", "1. ", "-"]
_ASCII_NAMES = [
    "AI", "Bio", "Health AI", "Arts, Culture", "Children's Fund", "2.0 Fund",
    "A&B", "Climate | Water", "Kids", "Fission", "Classic", "Office", "Stack",
]
_OTHER_ENTRIES = ["AI Lab", "Climate", "Biology", "Fund", "", "  ", "ArtsCulture"]


def _disguise(name: str, rng: random.Random) -> str:
    """A cell entry that `normalize_program` maps back to `name`."""
    out = []
    for ch in name:
        roll = rng.random()
        if ch == " ":
            out.append(rng.choice(_SPACES))
            continue
        if ch.lower() == "k" and roll < 0.2:
            out.append("K")  # Kelvin sign -> k
        elif roll < 0.5:
            out.append(ch.upper())
        else:
            out.append(ch.lower())
        if rng.random() < 0.15:
            out.append(rng.choice(_INVISIBLES))
    text = "".join(out)
    # Casefold expansions that land back on ASCII.
    if "ss" in text.lower() and rng.random() < 0.5:
        idx = text.lower().index("ss")
        text = text[:idx] + "ß" + text[idx + 2:]
    for lig, plain in (("ﬁ", "fi"), ("ﬀ", "ff"), ("ﬆ", "st")):
        if plain in text and rng.random() < 0.5:
            text = text.replace(plain, lig, 1)
    if rng.random() < 0.3:
        text = rng.choice(_SPACES) + text + rng.choice(_SPACES)
    return rng.choice(_BULLETS) + text


class CoarseClauseTests(unittest.TestCase):
    def test_clause_never_drops_a_row_program_match_accepts(self) -> None:
        rng = random.Random(20261126)
        checked_true = 0
        for _ in range(4000):
            names = frozenset(rng.sample(_ASCII_NAMES, rng.randint(1, 3)))
            prepared = frozenset(normalize_program(n) for n in names)
            entries = [
                _disguise(rng.choice(_ASCII_NAMES), rng) if rng.random() < 0.6
                else rng.choice(_OTHER_ENTRIES)
                for _ in range(rng.randint(1, 4))
            ]
            if rng.random() < 0.4:
                value: Any = entries
            else:
                value = "".join(
                    e + (rng.choice(_SEPARATORS) if i < len(entries) - 1 else "")
                    for i, e in enumerate(entries)
                )
            clause = program_coarse_clause("Program", prepared)
            self.assertIsNotNone(clause)
            if program_match(value, prepared):
                checked_true += 1
                for lower in (str.lower, _ascii_lower):
                    self.assertTrue(
                        evaluate_formula(clause, {"Program": value}, lower=lower),
                        f"clause dropped a true match: names={sorted(names)} value={value!r}",
                    )
        self.assertGreater(checked_true, 500, "the generator produced too few true matches")

    def test_clause_narrows_ordinary_rows(self) -> None:
        clause = program_coarse_clause("Program", AI.names)
        self.assertFalse(evaluate_formula(clause, {"Program": "Climate"}))
        self.assertFalse(evaluate_formula(clause, {"Program": None}))
        self.assertTrue(evaluate_formula(clause, {"Program": ["Bio", "AI"]}))
        # A danger character lets the cell through to Python.
        self.assertTrue(evaluate_formula(clause, {"Program": "A​I"}))
        self.assertTrue(program_match("A​I", AI.names))

    def test_no_clause_for_non_ascii_or_wordless_names(self) -> None:
        self.assertIsNone(program_coarse_clause("Program", _access("AI", "Educación").names))
        self.assertIsNone(program_coarse_clause("Program", _access("Ünïcode").names))
        self.assertIsNone(program_coarse_clause("Program", _access("AI", "--").names))
        self.assertIsNone(program_coarse_clause("Program", frozenset()))

    def test_non_ascii_names_still_filtered_in_python(self) -> None:
        # No clause, so Airtable returns everything; Python decides.
        value = "Educación"
        self.assertTrue(program_match(value, _access("Educación").names))
        self.assertFalse(program_match("Educacion", _access("Educación").names))

    def test_unusable_field_name_raises(self) -> None:
        from app.helpers.airtable_formulas import FormulaFieldError

        for bad in ("", "a}b", "{a", "a\\b"):
            with self.assertRaises(FormulaFieldError):
                program_coarse_clause(bad, AI.names)

    def test_literals_are_escaped(self) -> None:
        clause = program_coarse_clause("Program", _access("Children's Fund").names)
        self.assertIn("FIND('children', LOWER({Program} & ''))", clause)
        self.assertIn("FIND('s', LOWER({Program} & ''))", clause)
        self.assertNotIn("children's", clause)

    def test_danger_chars_are_complete(self) -> None:
        """Every non-ASCII character that could break a word of an ASCII name
        apart (removed by normalization) or create ASCII letters from
        non-ASCII ones (NFC/casefold) is in `_DANGER_CHARS`. Recomputed over
        all of Unicode, so a newer Python with new casefold data fails here
        instead of silently dropping rows."""
        word = re.compile(r"[a-z0-9]+")
        missing = []
        for cp in range(0x80, 0x110000):
            if 0xD800 <= cp <= 0xDFFF:
                continue
            ch = chr(cp)
            text = "x" + ch + "x"
            normalized = word.findall(normalize_program(text))
            if (
                normalized != word.findall(text.lower())
                or normalized != word.findall(_ascii_lower(text))
            ) and ch not in arf._DANGER_CHARS:
                missing.append(f"U+{cp:04X}")
        self.assertEqual(missing, [])


# ══════════════════════════════════════════════════════════════════════
#   Cache key (§4.6)
# ══════════════════════════════════════════════════════════════════════

_PIN_FILTERS = [{"field": "Status", "operator": "eq", "value": "Active"}]
# Keys produced by the COMMITTED pre-PF-3 `_widget_cache_fingerprint`
# (HEAD 046b490/d8fc89e), computed once and pinned here.
_PINNED_KEYS = {
    (AIRTABLE_WIDGET_TYPE, ("Name", "Owner"), True, "Owner"):
        "airtable:v1:widget_rows:aba1e4147b38960af15be6af34ac2a50",
    (AIRTABLE_WIDGET_TYPE, (), False, None):
        "airtable:v1:widget_rows:a4a6c360219b3f101f49ba112c1a229a",
    (AIRTABLE_METRIC_WIDGET_TYPE, None, True, "Owner"):
        "airtable:v1:widget_rows:a4a6c360219b3f101f49ba112c1a229a",
    (AIRTABLE_CHART_WIDGET_TYPE, None, False, None):
        "airtable:v1:widget_rows:a4a6c360219b3f101f49ba112c1a229a",
}


def _key(widget_type, selected, personalize, column, **extra) -> str:
    return build_key(
        "widget_rows",
        AirtableService._widget_cache_fingerprint(
            widget_type=widget_type, link="pin-link", url=FAKE_URL,
            selected_columns=list(selected) if selected is not None else None,
            filters=_PIN_FILTERS, personalize_enabled=personalize,
            personalize_column=column, **extra,
        ),
        version="v1",
    )


class CacheKeyTests(_ServiceBase):
    def test_filter_off_key_is_identical_to_the_committed_function(self) -> None:
        for (wt, sel, pe, pc), pinned in _PINNED_KEYS.items():
            with self.subTest(widget_type=wt, selected=sel):
                self.assertEqual(_key(wt, sel, pe, pc), pinned)
                self.assertEqual(_key(wt, sel, pe, pc, program_filter_column=None), pinned)
                # A stored field with the filter OFF changes nothing.
                self.assertEqual(
                    _key(wt, sel, pe, pc,
                         program_filter_column=program_cache_column(False, "Program")),
                    pinned,
                )

    def test_filter_on_changes_only_the_table_key(self) -> None:
        table = _key(AIRTABLE_WIDGET_TYPE, ("Name",), False, None)
        table_on = _key(AIRTABLE_WIDGET_TYPE, ("Name",), False, None, program_filter_column="Program")
        self.assertNotEqual(table, table_on)
        fp = AirtableService._widget_cache_fingerprint(
            widget_type=AIRTABLE_WIDGET_TYPE, link="l", url=FAKE_URL, selected_columns=["Name"],
            filters=None, personalize_enabled=False, personalize_column=None,
            program_filter_column="Program",
        )
        self.assertEqual(fp["programFilterColumn"], "Program")
        for wt in (AIRTABLE_METRIC_WIDGET_TYPE, AIRTABLE_CHART_WIDGET_TYPE):
            self.assertEqual(
                _key(wt, None, False, None, program_filter_column="Program"),
                _key(wt, None, False, None),
            )

    async def test_warm_then_read_uses_one_key_for_every_widget_type(self) -> None:
        for widget_type, read in (
            (AIRTABLE_WIDGET_TYPE, lambda s, kw: s.fetch_widget_rows_cached(
                link="pf3-warm", selected_columns=["Name"], **kw)),
            (AIRTABLE_WIDGET_TYPE, lambda s, kw: s.fetch_widget_full_rows_cached(
                link="pf3-warm", selected_columns=["Name"], **kw)),
            (AIRTABLE_METRIC_WIDGET_TYPE, lambda s, kw: s.fetch_widget_metric_cached(
                link="pf3-warm", aggregation="count", **kw)),
            (AIRTABLE_CHART_WIDGET_TYPE, lambda s, kw: s.fetch_widget_chart_cached(
                link="pf3-warm", group_field="Name", aggregation="count", **kw)),
        ):
            for access in (AI, ALL, NONE):
                with self.subTest(widget_type=widget_type, access=access):
                    service, cache, log = self._env()
                    outcome = await service.warm_widget_cache(
                        widget_type=widget_type, link="pf3-warm", url=FAKE_URL, api_key="pat",
                        selected_columns=["Name"], filters=None,
                        # The reader's stored personalize column, as the
                        # routes pass it to both.
                        personalize_enabled=False, personalize_column="Owner",
                        program_filter_enabled=True, program_filter_column="Program",
                    )
                    self.assertEqual(outcome, "refreshed")
                    if widget_type == AIRTABLE_WIDGET_TYPE:
                        self.assertIn("Program", log[0]["fields"])
                    walks = len(log)
                    await read(service, self._common(False, "a@e.com", _pf(access)))
                    self.assertEqual(len(log), walks, "the reader missed the warmed key")
                    self.assertEqual(len(cache.row_keys()), 1)

    async def test_warm_with_the_filter_off_matches_a_filter_off_reader(self) -> None:
        service, cache, log = self._env()
        await service.warm_widget_cache(
            widget_type=AIRTABLE_WIDGET_TYPE, link="pf3-off", url=FAKE_URL, api_key="pat",
            selected_columns=["Name"], filters=None, personalize_enabled=False,
            personalize_column="Owner", program_filter_enabled=False,
            program_filter_column="Program",
        )
        self.assertEqual(log[0]["fields"], ["Name"])
        await service.fetch_widget_rows_cached(
            link="pf3-off", selected_columns=["Name"], **self._common(False, "a@e.com", None)
        )
        self.assertEqual(len(log), 1)


# ══════════════════════════════════════════════════════════════════════
#   HTTP: routes, previews, warmers, Agent
# ══════════════════════════════════════════════════════════════════════

AGENT_TOKEN = "pf3-agent-sync-token"


class ProgramFilterHttpTests(_AirtableCacheFixture):
    ALICE = "alice@example.com"  # program AI
    BOB = "bob@example.com"  # program Bio
    CAROL = "carol@example.com"  # no programs
    ADMIN = "pf3-admin@example.com"  # real admin: All Scopes
    VIEWER = "viewer@example.com"  # view grant only, no programs

    def setUp(self) -> None:
        super().setUp()
        member = RoleV2(key="pf3_member", name="Member", is_public=False, is_system=False,
                        created_at=NOW)
        ai = ScopeV2(key="pf3_ai", name="AI", type="program", is_universal=False,
                     is_public=False, is_system=False, created_at=NOW)
        bio = ScopeV2(key="pf3_bio", name="Bio", type="program", is_universal=False,
                      is_public=False, is_system=False, created_at=NOW)
        self.db.add_all([member, ai, bio])
        self.db.commit()
        self._ids = {"member": member.id, "ai": ai.id, "bio": bio.id}
        for email, scope in ((self.ALICE, "ai"), (self.BOB, "bio")):
            user = self._seed_hub_user(email)
            self.db.add(RoleAssignmentV2(user_id=user.id, role_id=member.id,
                                         scope_id=self._ids[scope], created_at=NOW))
        self.db.commit()
        self._seed_hub_user(self.CAROL)

    # -- helpers ------------------------------------------------------------

    def _widget(self, link: str, *, widget_type=AIRTABLE_WIDGET_TYPE, grant: str = "view",
                **data: Any):
        component = self._seed_widget(
            link,
            widget_type=widget_type,
            extra_data={"programFilterEnabled": True, "programFilterColumn": "Program", **data},
        )
        for email in (self.ALICE, self.BOB, self.CAROL):
            self._grant(email=email, node=("component", component.id), level=grant)
        return component

    def _get(self, path: str, email: str, cache: FakeCacheService, log: list,
             records=RECORDS):
        headers = self._member_auth(email) if email == self.ADMIN else self._auth(email)
        with mock.patch(
            "app.services.airtable_service.Api", make_formula_api(records, log)
        ), mock.patch("app.services.airtable_service.get_cache_service", return_value=cache):
            return self.client.get(path, headers=headers)

    def _names(self, resp) -> set[str]:
        self.assertEqual(resp.status_code, 200, resp.text)
        return {row["Name"] for row in resp.json()["rows"]}

    # -- viewer routes ------------------------------------------------------

    def test_rows_and_full_rows_per_viewer_share_one_cached_entry(self) -> None:
        self._widget("pf3-http-rows", selectedColumns=["Name"], viewerControlsEnabled=True)
        cache, log = FakeCacheService(), []
        expected = {
            self.ALICE: {"Alpha", "Bravo"},
            self.BOB: {"Bravo", "Charlie"},
            self.CAROL: set(),
            self.ADMIN: {NAME_OF[i] for i in ALL_IDS},
        }
        for email, names in expected.items():
            for path in ("rows", "rows/full"):
                with self.subTest(email=email, path=path):
                    resp = self._get(f"/data/airtable/component/pf3-http-rows/{path}", email,
                                     cache, log)
                    self.assertEqual(self._names(resp), names)
                    body = resp.json()
                    self.assertFalse(body["personalize_blocked"])
                    self.assertEqual(body["fields"], ["Name"])
                    for row in body["rows"]:
                        self.assertNotIn("Program", row)
        self.assertEqual(len(log), 1, "viewers must share ONE cached walk")

    def test_metric_chart_and_drilldown_per_viewer(self) -> None:
        self._widget("pf3-http-metric", widget_type=AIRTABLE_METRIC_WIDGET_TYPE,
                     aggregation="count", clickAction="modal", drilldownTitleField="Name")
        self._widget("pf3-http-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE,
                     groupField="Name", aggregation="count", clickAction="modal",
                     drilldownTitleField="Name")
        cache, log = FakeCacheService(), []
        for email, names in (
            (self.ALICE, {"Alpha", "Bravo"}),
            (self.BOB, {"Bravo", "Charlie"}),
            (self.CAROL, set()),
        ):
            with self.subTest(email=email):
                metric = self._get("/data/airtable/component/pf3-http-metric/metric", email,
                                   cache, log)
                self.assertEqual(metric.json()["value"], len(names), metric.text)
                drill = self._get("/data/airtable/component/pf3-http-metric/drilldown", email,
                                  cache, log)
                self.assertEqual({r["fields"]["Name"] for r in drill.json()["rows"]}, names)
                chart = self._get("/data/airtable/component/pf3-http-chart/chart", email,
                                  cache, log)
                self.assertEqual({g["label"] for g in chart.json()["groups"]}, names)

    def test_stored_on_with_blank_field_blocks_everyone_without_reading_the_cache(self) -> None:
        self._widget("pf3-http-blank", programFilterColumn=None)
        cache = _SpyCache()
        for email in (self.ALICE, self.ADMIN):
            resp = self._get("/data/airtable/component/pf3-http-blank/rows", email, cache, [])
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue(resp.json()["personalize_blocked"])
            self.assertEqual(resp.json()["rows"], [])
        self.assertFalse(any(":widget_rows:" in k for k in cache.gets))

    def test_all_scopes_with_email_filter_still_gets_email_filtered(self) -> None:
        self._widget("pf3-http-admin-email", personalizeEnabled=True, personalizeColumn="Owner")
        resp = self._get("/data/airtable/component/pf3-http-admin-email/rows", self.ADMIN,
                         FakeCacheService(), [])
        # The admin's own email owns no row: email filter applies (D3).
        self.assertEqual(self._names(resp), set())

    def test_access_is_computed_in_the_request_thread_only_when_on(self) -> None:
        from app.routers import airtable as router_mod

        self._widget("pf3-http-on")
        off = self._seed_widget("pf3-http-off")
        self._grant(email=self.ALICE, node=("component", off.id))
        real = router_mod.program_access_for_user
        calls: list = []

        def spy(db, hub_user_id, closures=None):
            calls.append(closures)
            return real(db, hub_user_id, closures=closures)

        with mock.patch.object(router_mod, "program_access_for_user", side_effect=spy):
            self._get("/data/airtable/component/pf3-http-off/rows", self.ALICE,
                      FakeCacheService(), [])
            self.assertEqual(calls, [], "filter off must not compute program access")
            self._get("/data/airtable/component/pf3-http-on/rows", self.ALICE,
                      FakeCacheService(), [])
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0], router_mod._LazyRbacClosures)

    # -- warmers ------------------------------------------------------------

    def test_warm_on_save_and_cron_land_on_the_readers_key(self) -> None:
        self._seed_widget("pf3-http-warm", extra_data={"selectedColumns": ["Name"]})
        cache = FakeCacheService()
        auth = self._auth(self.ADMIN, roles=["Hub Admin"])
        lock = self.client.put(f"/v2/tabs/{self.root['documentId']}/lock", json={}, headers=auth)
        token = lock.json()["data"]["lock_token"]
        warm_log: list = []
        with mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, warm_log)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=cache
        ), mock.patch("app.routers.airtable.SessionLocalV2", self._session_factory), mock.patch(
            # D10 (PF-4): the token must read the schema to turn the filter on.
            "app.services.airtable_service.AirtableService.check_schema_permission",
            return_value=True,
        ):
            resp = self.client.put(
                "/data/airtable/component/pf3-http-warm/config",
                json={"programFilterEnabled": True, "programFilterColumn": "Program"},
                headers={**auth, "X-Edit-Tokens": token},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["search_updates"][0]["action"], "upsert")
        self.assertTrue(warm_log, "warm-on-save should have walked")
        self.assertIn("Program", warm_log[0]["fields"])

        read_log: list = []
        alice_comp = self.db.query(ComponentV2).filter_by(link="pf3-http-warm").first()
        self._grant(email=self.ALICE, node=("component", alice_comp.id))
        resp = self._get("/data/airtable/component/pf3-http-warm/rows", self.ALICE, cache, read_log)
        self.assertEqual(self._names(resp), {"Alpha", "Bravo"})
        self.assertEqual(read_log, [], "reader missed the key warm-on-save wrote")

        # Cron refresh: a fresh cache, same key.
        cron_cache, cron_log = FakeCacheService(), []
        with mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, cron_log)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=cron_cache
        ), mock.patch(
            "app.routers.airtable.get_settings",
            return_value=SimpleNamespace(CACHE_REFRESH_TOKEN="tok"),
        ):
            resp = self.client.post("/data/airtable/cache/refresh?link=pf3-http-warm",
                                    headers={"X-Sync-Token": "tok"})
        self.assertEqual(resp.json()["refreshed"], 1, resp.text)
        read_log = []
        resp = self._get("/data/airtable/component/pf3-http-warm/rows", self.BOB, cron_cache,
                         read_log)
        self.assertEqual(read_log, [], "reader missed the key the cron wrote")

    # -- previews -----------------------------------------------------------

    def _post(self, path: str, email: str, body: dict, log: list | None = None):
        log = [] if log is None else log
        with mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, log)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=FakeCacheService()
        ):
            return self.client.post(path, json=body, headers=self._auth(email))

    def test_previews_use_the_body_settings_and_the_callers_programs(self) -> None:
        component = self._widget("pf3-http-preview", grant="edit")
        # The STORED setting is on; the body turns it off: the body wins in
        # a preview (the editor is previewing unsaved settings).
        resp = self._post("/data/airtable/component/preview", self.ALICE,
                          {"link": "pf3-http-preview", "programFilterEnabled": False})
        self.assertEqual(self._names(resp), {NAME_OF[i] for i in ALL_IDS})

        body = {"link": "pf3-http-preview", "programFilterEnabled": True,
                "programFilterColumn": "Program"}
        for email, names in ((self.ALICE, {"Alpha", "Bravo"}), (self.BOB, {"Bravo", "Charlie"})):
            resp = self._post("/data/airtable/component/preview", email, body)
            self.assertEqual(self._names(resp), names)
            self.assertEqual(resp.json()["unpersonalized_row_count"], 6)
            chart = self._post("/data/airtable/component/chart/preview", email,
                               {**body, "groupField": "Name", "aggregation": "count"})
            self.assertEqual(chart.status_code, 200, chart.text)
            self.assertEqual({g["label"] for g in chart.json()["groups"]}, names)

        blank = self._post("/data/airtable/component/preview", self.ALICE,
                           {**body, "programFilterColumn": ""})
        self.assertTrue(blank.json()["personalize_blocked"])
        self.assertEqual(blank.json()["rows"], [])
        self.assertTrue(component.id)

    def test_preview_edit_gate_is_unchanged(self) -> None:
        component = self._seed_widget("pf3-http-gate")
        self._grant(email=self.VIEWER, node=("component", component.id), level="view")
        body = {"link": "pf3-http-gate", "programFilterEnabled": True,
                "programFilterColumn": "Program"}
        for path in ("/data/airtable/component/preview", "/data/airtable/component/chart/preview"):
            extra = {"groupField": "Name", "aggregation": "count"} if "chart" in path else {}
            resp = self._post(path, self.VIEWER, {**body, **extra})
            self.assertEqual(resp.status_code, 404, resp.text)

    def test_own_token_preview_uses_the_callers_programs(self) -> None:
        body = {"pat": "own-pat", "sourceUrl": FAKE_URL, "programFilterEnabled": True,
                "programFilterColumn": "Program"}
        resp = self._post("/data/airtable/component/preview", self.ALICE, body)
        self.assertEqual(self._names(resp), {"Alpha", "Bravo"})
        log: list = []
        resp = self._post("/data/airtable/component/preview", self.CAROL, body, log)
        self.assertEqual(self._names(resp), set())
        self.assertEqual(len(log), 1, "no programs: only the unfiltered read for `fields`")

    # -- Agent --------------------------------------------------------------

    def _agent_settings(self):
        return mock.patch(
            "app.routers.airtable.get_settings",
            return_value=SimpleNamespace(AGENT_SYNC_TOKEN=AGENT_TOKEN),
        )

    def _agent_headers(self, email: str) -> dict:
        payload = json.dumps(
            {"v": 1, "iat": int(time.time()), "email": email, "roles": []},
            separators=(",", ":"),
        ).encode("utf-8")
        encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        signature = hmac.new(
            AGENT_TOKEN.encode("utf-8"),
            b"renphil-airtable-personal-v1:" + encoded.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "X-Sync-Token": AGENT_TOKEN,
            "X-RenPhil-Agent-Context": encoded,
            "X-RenPhil-Agent-Signature": signature,
        }

    def test_index_snapshot_withholds_rows_with_only_the_program_filter(self) -> None:
        self._widget("pf3-idx-on")
        self._widget("pf3-idx-blank", programFilterColumn=None)
        self._widget("pf3-idx-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE,
                     groupField="Name", aggregation="count")
        self._seed_widget("pf3-idx-off")
        log: list = []
        with self._agent_settings(), mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, log)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=FakeCacheService()
        ):
            for link in ("pf3-idx-on", "pf3-idx-blank", "pf3-idx-chart"):
                with self.subTest(link=link):
                    resp = self.client.get(f"/data/airtable/component/{link}/index-snapshot",
                                           headers={"X-Sync-Token": AGENT_TOKEN})
                    self.assertEqual(resp.status_code, 200, resp.text)
                    body = resp.json()
                    self.assertEqual(body["rows"], [])
                    self.assertFalse(body["row_data_included"])
                    self.assertEqual(body["reason"], "personalized_live_only")
                    self.assertTrue(body["personalize_enabled"])
                    self.assertTrue(body["available"])
            self.assertEqual(log, [], "a withheld snapshot must not fetch rows")
            control = self.client.get("/data/airtable/component/pf3-idx-off/index-snapshot",
                                      headers={"X-Sync-Token": AGENT_TOKEN})
        self.assertEqual(control.json()["reason"], "shared_rows")
        self.assertEqual(len(control.json()["rows"]), 6)

    def test_index_snapshot_withheld_without_a_token_is_still_available(self) -> None:
        # `available=false` makes the Agent KEEP its previous rows, which can be
        # the unfiltered rows indexed before a filter was turned on. A withheld
        # snapshot is complete without any Airtable read, so it is always
        # available, token or not (PF-6 open item 1). Both filters, Table + Chart.
        self._widget("pf6-idx-nopat", pat=None)
        self._widget("pf6-idx-nopat-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE,
                     groupField="Name", aggregation="count", pat=None)
        self._seed_widget("pf6-idx-nopat-email", extra_data={
            "pat": None, "personalizeEnabled": True, "personalizeColumn": "Owner"})
        self._seed_widget("pf6-idx-nopat-off", extra_data={"pat": None})
        log: list = []
        with self._agent_settings(), mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, log)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=FakeCacheService()
        ):
            for link in ("pf6-idx-nopat", "pf6-idx-nopat-chart", "pf6-idx-nopat-email"):
                with self.subTest(link=link):
                    resp = self.client.get(f"/data/airtable/component/{link}/index-snapshot",
                                           headers={"X-Sync-Token": AGENT_TOKEN})
                    self.assertEqual(resp.status_code, 200, resp.text)
                    body = resp.json()
                    self.assertEqual(body["rows"], [])
                    self.assertFalse(body["row_data_included"])
                    self.assertEqual(body["reason"], "personalized_live_only")
                    self.assertTrue(body["available"])
            # Control: no filter and no token still says "keep what you have".
            control = self.client.get("/data/airtable/component/pf6-idx-nopat-off/index-snapshot",
                                      headers={"X-Sync-Token": AGENT_TOKEN})
        self.assertEqual(log, [], "no token: nothing may be fetched")
        self.assertEqual(control.status_code, 200, control.text)
        self.assertFalse(control.json()["available"])
        self.assertEqual(control.json()["reason"], "source_credentials_unavailable")

    def test_personal_context_is_per_user(self) -> None:
        self._widget("pf3-pc-table", selectedColumns=["Name"])
        self._widget("pf3-pc-metric", widget_type=AIRTABLE_METRIC_WIDGET_TYPE,
                     aggregation="count")
        self._widget("pf3-pc-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE,
                     groupField="Name", aggregation="count")
        # Email filter alone, for contrast: still included, still email based.
        email_only = self._seed_widget("pf3-pc-email", extra_data={
            "personalizeEnabled": True, "personalizeColumn": "Owner",
            "selectedColumns": ["Name"]})
        for email in (self.ALICE, self.BOB, self.CAROL):
            self._grant(email=email, node=("component", email_only.id))
        cache = FakeCacheService()
        results = {}
        with self._agent_settings(), mock.patch(
            "app.services.airtable_service.Api", make_formula_api(RECORDS, [])
        ), mock.patch("app.services.airtable_service.get_cache_service", return_value=cache):
            for email in (self.ALICE, self.BOB, self.CAROL):
                resp = self.client.get("/data/airtable/personal-context",
                                       headers=self._agent_headers(email))
                self.assertEqual(resp.status_code, 200, resp.text)
                results[email] = {s["component_link"]: s for s in resp.json()["sources"]}

        expected = {
            self.ALICE: {"Alpha", "Bravo"},
            self.BOB: {"Bravo", "Charlie"},
            self.CAROL: set(),
        }
        for email, names in expected.items():
            with self.subTest(email=email):
                sources = results[email]
                self.assertNotIn("pf3-pc-chart", sources)
                table = sources["pf3-pc-table"]
                self.assertTrue(table["available"], table)
                self.assertEqual({r["Name"] for r in table["rows"]}, names)
                self.assertEqual(sources["pf3-pc-metric"]["value"], len(names))
                # Program-only widgets got no email filter: alice@ owns no
                # row, yet sees her program's rows. The email-only widget
                # still filters by email (no one here owns a row).
                self.assertEqual(sources["pf3-pc-email"]["rows"], [])


if __name__ == "__main__":
    unittest.main()
