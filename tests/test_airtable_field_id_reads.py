"""FI-3: every Airtable widget read by field ID
(plan_airtable_field_ids_2026-11-26.md §4.3, §7).

Airtable is never called: `FakeAirtable` serves records keyed by field ID and
answers like the real records API (FI-0):

* `fields[]`, `sort` and formula references by ID or by name (names follow
  whoever holds the name NOW; formula names without regard to case);
* rows keyed by ID with `use_field_ids`, by current name without;
* `UNKNOWN_FIELD_NAME` (as sent) for an unknown `fields[]` / `sort`
  reference, `INVALID_FILTER_BY_FORMULA` (lowercased) for a formula one;
* renames, deletes and name reuse between calls, a schema that can be
  refused, and IDs that can be rejected on purpose (the F13 fallback).

Formulas: only the shapes these tests use are evaluated (the email clause,
`{ref} = 'value'`, `AND`); anything else passes every row (a pre-filter).
"""

from __future__ import annotations

import json
import logging
import os
import re
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest import mock

import requests
from requests.exceptions import HTTPError

from app.helpers import airtable_field_ids as fi
from app.helpers import airtable_personalize as ap
from app.helpers.airtable_field_ids import FieldInfo, FieldList
from app.helpers.exceptions import AirtableError
from app.services.airtable_field_resolution import (
    FieldIdRead,
    plan_read,
    resolve_read,
    widget_settings,
)
from app.services.airtable_service import AirtableService
from app.services.gridstack_service import (
    AIRTABLE_CHART_WIDGET_TYPE,
    AIRTABLE_METRIC_WIDGET_TYPE,
    AIRTABLE_WIDGET_TYPE,
)
from tests.test_airtable_widget_cache import FakeCacheService

URL = "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwFAKE00000000CC"
BASE, TABLE = "appFAKE00000000AA", "tblFAKE00000000BB"

F_NAME = "fldNAME0000000001"
F_EMAIL = "fldEMAIL000000001"
F_AMOUNT = "fldAMOUNT00000001"
F_STATUS = "fldSTATUS00000001"
F_NEW = "fldNEWFIELD000001"


def _error(status: int, kind: str, message: str) -> HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps({"error": {"type": kind, "message": message}}).encode()
    return HTTPError(f"{status} {kind}", response=response)


class FakeAirtable:
    """One table, its records stored by field ID."""

    def __init__(self) -> None:
        self.fields: list[list[str]] = [
            [F_NAME, "Name"],
            [F_EMAIL, "Email"],
            [F_AMOUNT, "Amount"],
            [F_STATUS, "Status"],
        ]
        self.records: list[dict[str, Any]] = [
            {"id": "rec1", "fields": {F_NAME: "A", F_EMAIL: "amy@x.org", F_AMOUNT: 10, F_STATUS: "Open"}},
            {"id": "rec2", "fields": {F_NAME: "B", F_EMAIL: "bob@x.org", F_AMOUNT: 5, F_STATUS: "Done"}},
            {"id": "rec3", "fields": {F_NAME: "C", F_EMAIL: "amy@x.org", F_AMOUNT: 7, F_STATUS: "Open"}},
        ]
        self.calls: list[dict[str, Any]] = []
        self.schema_calls = 0
        self.schema_denied = False
        # Where IDs are refused (simulates Airtable no longer accepting IDs):
        # any of "formula", "fields", "sort".
        self.reject_ids_in: set[str] = set()
        # When False the formula is ignored (every row passes): proves the
        # Python email check runs on its own.
        self.apply_formula = True
        # Every formula reference refused, names included (a second rejection).
        self.reject_every_formula_ref = False

    # ── table changes ──────────────────────────────────────────────────
    def rename(self, field_id: str, name: str) -> None:
        for entry in self.fields:
            if entry[0] == field_id:
                entry[1] = name

    def add(self, field_id: str, name: str, values: dict[str, Any]) -> None:
        self.fields.append([field_id, name])
        for record in self.records:
            if record["id"] in values:
                record["fields"][field_id] = values[record["id"]]

    def delete(self, field_id: str) -> None:
        self.fields = [entry for entry in self.fields if entry[0] != field_id]
        for record in self.records:
            record["fields"].pop(field_id, None)

    def field_list(self, read_at: datetime | None = None) -> FieldList:
        return FieldList(
            [FieldInfo(id=fid, name=name) for fid, name in self.fields],
            read_at=read_at or datetime.now(timezone.utc),
        )

    # ── reference resolution as Airtable does it ───────────────────────
    def _id_of(self, ref: str, *, ignore_case: bool) -> str | None:
        for fid, name in self.fields:
            if ref == fid:
                return fid
        for fid, name in self.fields:
            if (name.casefold() == ref.casefold()) if ignore_case else (name == ref):
                return fid
        return None

    def _name_of(self, fid: str) -> str:
        return next(name for f, name in self.fields if f == fid)

    # ── the records API ────────────────────────────────────────────────
    def list_records(self, options: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(json.loads(json.dumps(options, default=str)))
        projection = None
        if options.get("fields"):
            projection = []
            for ref in options["fields"]:
                if "fields" in self.reject_ids_in and fi.is_field_id(ref):
                    raise _error(422, "UNKNOWN_FIELD_NAME", f'Unknown field name: "{ref}"')
                fid = self._id_of(ref, ignore_case=False)
                if fid is None:
                    raise _error(422, "UNKNOWN_FIELD_NAME", f'Unknown field name: "{ref}"')
                projection.append(fid)
        rows = list(self.records)
        formula = options.get("formula")
        if formula:
            refs = fi.formula_references(formula)
            for ref in refs:
                bad = self.reject_every_formula_ref or (
                    "formula" in self.reject_ids_in and fi.is_field_id(ref)
                ) or (
                    self._id_of(ref, ignore_case=True) is None
                )
                if bad:
                    raise _error(
                        422,
                        "INVALID_FILTER_BY_FORMULA",
                        "The formula for filtering records is invalid: Unknown field names: "
                        + ref.lower(),
                    )
            if self.apply_formula:
                rows = [r for r in rows if self._matches(formula, r)]
        for level in reversed(options.get("sort") or []):
            desc = level.startswith("-")
            ref = level[1:] if desc else level
            if "sort" in self.reject_ids_in and fi.is_field_id(ref):
                raise _error(422, "UNKNOWN_FIELD_NAME", f'Unknown field name: "{ref}"')
            fid = self._id_of(ref, ignore_case=False)
            if fid is None:
                raise _error(422, "UNKNOWN_FIELD_NAME", f'Unknown field name: "{ref}"')
            rows = sorted(rows, key=lambda r: str(r["fields"].get(fid, "")), reverse=desc)
        limit = options.get("max_records")
        if limit:
            rows = rows[:limit]
        page_size = options.get("page_size", 100)
        start = int(options.get("offset") or 0)
        page = rows[start : start + page_size]
        by_id = bool(options.get("use_field_ids"))
        known = {fid for fid, _ in self.fields}
        out = []
        for record in page:
            values = {
                fid: v
                for fid, v in record["fields"].items()
                if fid in known and (projection is None or fid in projection)
            }
            if not by_id:
                values = {self._name_of(fid): v for fid, v in values.items()}
            out.append({"id": record["id"], "fields": values})
        nxt = str(start + page_size) if start + page_size < len(rows) else None
        return {"records": out, "offset": nxt}

    def _value(self, ref: str, record: dict[str, Any]) -> Any:
        fid = self._id_of(ref, ignore_case=True)
        return record["fields"].get(fid) if fid else None

    def _matches(self, formula: str, record: dict[str, Any]) -> bool:
        formula = formula.strip()
        if formula.startswith("AND(") and formula.endswith(")"):
            return all(self._matches(part, record) for part in _split_args(formula[4:-1]))
        email = re.match(r"FIND\(',(.*?),', ',' & .*?\{([^{}]*)\}", formula)
        if email:
            return ap.personalize_match(self._value(email.group(2), record), email.group(1))
        eq = re.fullmatch(r"\{([^{}]*)\} = '(.*)'", formula)
        if eq:
            return str(self._value(eq.group(1), record) or "") == eq.group(2)
        return True

    # ── pyairtable.Api stand-in ────────────────────────────────────────
    def api_class(self):
        fake = self

        class _Urls:
            records = "fake://records"
            records_post = "fake://records/listRecords"

        class _Table:
            urls = _Urls()

        class _Schema:
            def table(self, table_id: str):
                fake.schema_calls += 1
                if fake.schema_denied:
                    raise _error(403, "INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND", "denied")
                return SimpleNamespace(
                    fields=[
                        SimpleNamespace(id=fid, name=name, type="singleLineText", options=None)
                        for fid, name in fake.fields
                    ]
                )

        class _Base:
            def schema(self):
                return _Schema()

        class _Api:
            def __init__(self, api_key: str, *, retry_strategy: object = None) -> None:
                self.api_key = api_key

            def table(self, base_id: str, table_id: str):
                return _Table()

            def base(self, base_id: str):
                return _Base()

            def request(self, method, url, fallback=None, options=None):
                return fake.list_records(dict(options or {}))

        return _Api


def _split_args(text: str) -> list[str]:
    parts, depth, quote, start, i = [], 0, False, 0, 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                quote = False
        elif ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return [p.strip() for p in parts]


def _settings(**overrides: Any) -> SimpleNamespace:
    values = dict(
        AIRTABLE_API_KEY="fake-master-key",
        AIRTABLE_CACHE_TTL_SECONDS=1800,
        AIRTABLE_CACHE_MAX_ROWS=10_000,
        AIRTABLE_CACHE_MAX_BYTES=5_000_000,
        AIRTABLE_CACHE_MIN_REFRESH_SECONDS=0,
        AIRTABLE_CACHE_REFRESH_LOCK_SECONDS=300,
        AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS=60,
        AIRTABLE_CACHE_REFRESH_NEGATIVE_TTL_SECONDS=900,
        AIRTABLE_SCHEMA_CACHE_TTL_SECONDS=21_600,
        AIRTABLE_WIDGET_FULL_VIEW_MAX_ROWS=10_000,
        AIRTABLE_WIDGET_FULL_VIEW_PAGE_SIZE=100,
        AIRTABLE_CHART_DEFAULT_MAX_GROUPS=10,
        AIRTABLE_CHART_MAX_GROUPS=50,
        AIRTABLE_CACHE_LOCK_RETRY_MAX_ATTEMPTS=2,
        AIRTABLE_CACHE_LOCK_RETRY_BASE_INTERVAL_SECONDS=0.0,
        AIRTABLE_CACHE_BASE_LOCK_JITTER_MIN_SECONDS=0.0,
        AIRTABLE_CACHE_BASE_LOCK_JITTER_MAX_SECONDS=0.0,
        AIRTABLE_CACHE_FINGERPRINT_LOCK_JITTER_GAP_SECONDS=0.0,
        AIRTABLE_CACHE_FINGERPRINT_LOCK_JITTER_RANGE_SECONDS=0.0,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


RECORD = {F_NAME: ["Name"], F_EMAIL: ["Email"], F_AMOUNT: ["Amount"], F_STATUS: ["Status"]}


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.airtable = FakeAirtable()
        self.cache = FakeCacheService(enabled=True)
        patches = [
            mock.patch("app.services.airtable_service.Api", self.airtable.api_class()),
            mock.patch("app.services.airtable_service.get_cache_service", return_value=self.cache),
            mock.patch("app.services.airtable_service.AirtableService._WALK_THROTTLE_SECONDS", 0),
            mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "false"}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = AirtableService(_settings())

    def cache_list(self, read_at: datetime | None = None) -> None:
        """Put the fake's CURRENT field list in the shared schema cache."""
        key = self.cache.build_key("widget_field_list", {"base_id": BASE, "table_id": TABLE})
        self.cache.store[key] = {
            "field_list_v": 1,
            "hints": {},
            "fields": self.airtable.field_list().to_cache(),
            "read_at": (read_at or datetime.now(timezone.utc)).isoformat(),
        }

    async def resolve(self, settings: dict[str, Any], record: Any = RECORD, **kw):
        return await resolve_read(
            self.service, url=URL, api_key="pat", settings=settings, field_names=record, **kw
        )

    async def rows(self, settings: dict[str, Any], record: Any = RECORD, *, email="amy@x.org", link="w1"):
        res = await self.resolve(settings, record)
        rs = res.settings
        resp = await self.service.fetch_widget_rows_cached(
            link=link,
            url=URL,
            api_key="pat",
            caller_email=email,
            selected_columns=rs.get("selectedColumns") or None,
            filters=rs.get("filters") or None,
            personalize_enabled=bool(rs.get("personalizeEnabled")),
            personalize_column=rs.get("personalizeColumn"),
            id_read=res.id_read,
        )
        return res, resp

    async def metric(self, settings: dict[str, Any], record: Any = RECORD, link="m1"):
        res = await self.resolve(settings, record)
        rs = res.settings
        return await self.service.fetch_widget_metric_cached(
            link=link,
            url=URL,
            api_key="pat",
            caller_email="amy@x.org",
            aggregation=rs.get("aggregation") or "count",
            sum_field=rs.get("sumField"),
            filters=rs.get("filters") or None,
            personalize_enabled=bool(rs.get("personalizeEnabled")),
            personalize_column=rs.get("personalizeColumn"),
            id_read=res.id_read,
        )

    async def chart(self, settings: dict[str, Any], record: Any = RECORD, link="c1"):
        res = await self.resolve(settings, record)
        rs = res.settings
        return await self.service.fetch_widget_chart_cached(
            link=link,
            url=URL,
            api_key="pat",
            caller_email="amy@x.org",
            group_field=rs.get("groupField"),
            aggregation=rs.get("aggregation") or "count",
            sum_field=rs.get("sumField"),
            filters=rs.get("filters") or None,
            id_read=res.id_read,
        )


# ══ pure: the module additions ═════════════════════════════════════════


class PureAdditionsTests(unittest.TestCase):
    def test_a_name_in_another_case_resolves_when_unique(self) -> None:
        listed = FieldList([FieldInfo(F_STATUS, "Status"), FieldInfo(F_NAME, "Name")])
        res = fi.resolve_settings({"groupField": "status"}, None, listed)
        self.assertEqual(res.settings["groupField"], F_STATUS)
        self.assertEqual(res.missing, [])

    def test_an_ambiguous_case_match_stays_missing(self) -> None:
        listed = FieldList([FieldInfo(F_STATUS, "Status"), FieldInfo(F_NAME, "STATUS")])
        res = fi.resolve_settings({"groupField": "status"}, None, listed)
        self.assertEqual(res.settings["groupField"], "status")
        self.assertEqual([m.name for m in res.missing], ["status"])

    def test_formula_ids_become_names_outside_literals_only(self) -> None:
        formula = f"AND({{{F_STATUS}}} = '{{{F_NAME}}}', {{Name}} = 'x')"
        out = fi.formula_ids_to_names(formula, {F_STATUS: "Status", F_NAME: "Name"})
        self.assertEqual(out, f"AND({{Status}} = '{{{F_NAME}}}', {{Name}} = 'x')")

    def test_a_name_that_cannot_go_in_a_formula_raises(self) -> None:
        from app.helpers.airtable_formulas import FormulaFieldError

        with self.assertRaises(FormulaFieldError):
            fi.formula_ids_to_names(f"{{{F_STATUS}}} = 'x'", {F_STATUS: "Bad} name"})

    def test_rejected_references_both_error_shapes(self) -> None:
        refs = [F_STATUS, "Name"]
        self.assertEqual(
            fi.rejected_references("UNKNOWN_FIELD_NAME", f'Unknown field name: "{F_STATUS}"', refs),
            [F_STATUS],
        )
        self.assertEqual(
            fi.rejected_references(
                "INVALID_FILTER_BY_FORMULA",
                "The formula for filtering records is invalid: Unknown field names: "
                + F_STATUS.lower(),
                refs,
            ),
            [F_STATUS],
        )
        self.assertEqual(fi.rejected_references("OTHER", "x", refs), [])

    def test_label_map_prefers_the_list_and_never_reuses_a_label(self) -> None:
        listed = FieldList([FieldInfo(F_STATUS, "Status")])
        labels = fi.label_map(listed, {F_STATUS: ["Old"], F_NAME: ["Status"], F_EMAIL: ["Email"]})
        self.assertEqual(labels, {F_STATUS: "Status", F_EMAIL: "Email"})

    def test_labelled_settings_reports_names(self) -> None:
        out = fi.labelled_settings(
            {"selectedColumns": [F_NAME, "Other"], "sumField": F_AMOUNT}, {F_NAME: "Name", F_AMOUNT: "Amount"}
        )
        self.assertEqual(out, {"selectedColumns": ["Name", "Other"], "sumField": "Amount"})


# ══ the resolve step ═══════════════════════════════════════════════════


class PlanReadTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.listed = FakeAirtable().field_list()

    def test_no_record_and_names_is_the_name_path_and_asks_for_a_sync(self) -> None:
        res = plan_read({"sumField": "Amount"}, None, self.listed)
        self.assertFalse(res.by_id)
        self.assertIsNone(res.id_read)
        self.assertEqual(res.settings, {"sumField": "Amount"})
        self.assertTrue(res.needs_sync)

    def test_a_record_and_a_list_reads_by_id(self) -> None:
        res = plan_read({"sumField": "Amount"}, {F_AMOUNT: ["Amount"]}, self.listed)
        self.assertTrue(res.by_id)
        self.assertEqual(res.settings["sumField"], F_AMOUNT)
        self.assertFalse(res.needs_sync)

    def test_saved_ids_without_a_list_read_by_id_with_last_known_names(self) -> None:
        res = plan_read({"sumField": F_AMOUNT}, {F_AMOUNT: ["Amount"]}, None)
        self.assertTrue(res.by_id)
        self.assertEqual(res.id_read.labels, {F_AMOUNT: "Amount"})
        self.assertFalse(res.needs_sync)

    def test_a_record_with_names_and_no_list_is_the_name_path(self) -> None:
        res = plan_read({"sumField": "Amount"}, RECORD, None)
        self.assertFalse(res.by_id)
        self.assertFalse(res.needs_sync)

    def test_saved_ids_without_a_record_never_use_the_shared_list(self) -> None:
        res = plan_read({"sumField": F_AMOUNT}, None, self.listed)
        self.assertTrue(res.by_id)
        self.assertIsNone(res.id_read.field_list, "the token rule: no record, no shared list")
        self.assertTrue(res.needs_sync)

    def test_both_formats_without_a_list_translate_the_names_the_record_knows(self) -> None:
        settings = {"aggregation": "sum", "sumField": "Amount", "groupField": "Unknown",
                    "personalizeEnabled": True, "personalizeColumn": F_EMAIL}
        res = plan_read(settings, RECORD, None)
        self.assertTrue(res.by_id)
        self.assertEqual(res.settings["sumField"], F_AMOUNT, "a name can't match rows keyed by ID")
        self.assertEqual(res.settings["groupField"], "Unknown", "a name the record lacks stays")
        with_list = plan_read(settings, RECORD, self.listed)
        self.assertEqual(res.settings["sumField"], with_list.settings["sumField"], "same cache key")

    def test_saved_ids_with_no_record_and_no_list_show_as_ids(self) -> None:
        res = plan_read({"selectedColumns": [F_NAME, F_AMOUNT]}, None, None)
        self.assertTrue(res.id_read.show_unknown_ids)
        self.assertEqual(res.id_read.labels_for([F_NAME, F_AMOUNT]), [F_NAME, F_AMOUNT])
        self.assertEqual(
            res.id_read.relabel_row({"id": "rec1", F_NAME: "A", F_AMOUNT: 10}),
            {"id": "rec1", F_NAME: "A", F_AMOUNT: 10},
        )
        self.assertEqual(res.field_ids_out([F_NAME]), {F_NAME: F_NAME})

    def test_an_unknown_id_is_still_left_out_with_a_record_or_a_list(self) -> None:
        other = "fldZZZZZZZZZZZZZZ"
        for res in (
            plan_read({"selectedColumns": [F_NAME]}, RECORD, None),
            plan_read({"selectedColumns": [F_NAME]}, RECORD, self.listed),
        ):
            self.assertFalse(res.id_read.show_unknown_ids)
            self.assertEqual(res.id_read.labels_for([F_NAME, other]), ["Name"])
            self.assertEqual(res.id_read.relabel_row({"id": "r", other: 1}), {"id": "r"})

    def test_a_newer_name_in_the_list_asks_for_a_sync(self) -> None:
        res = plan_read({"sumField": "Amount"}, {F_AMOUNT: ["Old amount"]}, self.listed)
        self.assertTrue(res.needs_sync)

    def test_setting_on_and_a_name_asks_for_a_sync(self) -> None:
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true"}):
            res = plan_read({"sumField": "Amount"}, {F_AMOUNT: ["Amount"]}, self.listed)
        self.assertTrue(res.needs_sync)

    def test_widget_settings_merges_the_protected_field_settings(self) -> None:
        merged = widget_settings({"filters": []}, {"personalizeColumn": "Email", "pat": "x", "sourceUrl": URL})
        self.assertEqual(merged, {"filters": [], "personalizeColumn": "Email"})


# ══ read paths ═════════════════════════════════════════════════════════


class NamePathTests(_Base):
    """A widget without a record: exactly today's code."""

    async def test_no_record_makes_today_s_requests_and_key(self) -> None:
        settings = {"selectedColumns": ["Name", "Amount"], "filters": []}
        res, resp = await self.rows(settings, record=None)
        self.assertIsNone(res.id_read)
        # Only today's hints read (cache-first, `fetch_table_field_hints`):
        # no field list was read for this widget.
        self.assertEqual(self.airtable.schema_calls, 1)
        self.assertTrue(all("use_field_ids" not in c for c in self.airtable.calls))
        self.assertEqual(self.airtable.calls[0]["fields"], ["Name", "Amount"])
        # Today's fingerprint spelled out (not built by the function under
        # test), so a key change on the name path can't hide.
        today = self.cache.build_key(
            "widget_rows",
            {
                "link": "w1",
                "sourceUrl": URL,
                "selectedColumns": ["Name", "Amount"],
                "filters": [],
                "personalizeEnabled": False,
                "personalizeColumn": None,
            },
        )
        self.assertIn(today, self.cache.store)
        self.assertEqual(resp.fields, ["Name", "Amount"])
        self.assertEqual(resp.field_names, {})

    async def test_no_record_live_path_sends_today_s_formula(self) -> None:
        self.cache.enabled = False
        settings = {"selectedColumns": ["Name"], "personalizeEnabled": True, "personalizeColumn": "Email"}
        await self.rows(settings, record=None)
        (call,) = self.airtable.calls
        self.assertEqual(call["fields"], ["Name"], "no email field added on the name path")
        self.assertIn("{Email}", call["formula"])
        self.assertNotIn("use_field_ids", call)


class TableByIdTests(_Base):
    async def test_cached_table_reads_by_id_and_shows_current_names(self) -> None:
        self.cache_list()
        _res, resp = await self.rows({"selectedColumns": ["Name", "Amount"]})
        walk = self.airtable.calls[0]
        self.assertEqual(walk["fields"], [F_NAME, F_AMOUNT])
        self.assertTrue(walk["use_field_ids"], "fields[] by ID always with use_field_ids")
        self.assertEqual(resp.fields, ["Name", "Amount"])
        self.assertEqual(resp.rows[0], {"id": "rec1", "Name": "A", "Amount": 10})
        key = [k for k in self.cache.store if k.startswith("airtable:v1:widget_rows")][0]
        self.assertTrue(self.cache.store[key]["field_ids"])

    async def test_converting_or_an_old_tab_changes_no_key(self) -> None:
        self.cache_list()
        await self.rows({"selectedColumns": ["Name", "Amount"], "filters": [{"field": "Status", "operator": "eq", "value": "Open"}]})
        walks = len(self.airtable.calls)
        _res, resp = await self.rows({
            "selectedColumns": [F_NAME, F_AMOUNT],
            "filters": [{"field": F_STATUS, "operator": "eq", "value": "Open"}],
        })
        self.assertEqual(len(self.airtable.calls), walks, "the converted widget reads the same entry")
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])

    async def test_a_rename_after_the_walk_needs_no_rewalk(self) -> None:
        self.cache_list()
        await self.rows({"selectedColumns": [F_NAME, F_AMOUNT]})
        walks = len(self.airtable.calls)
        self.airtable.rename(F_AMOUNT, "Total")
        self.cache_list()  # the list refreshed (the job's run)
        _res, resp = await self.rows({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertEqual(len(self.airtable.calls), walks)
        self.assertEqual(resp.fields, ["Name", "Total"])
        self.assertEqual([r["Total"] for r in resp.rows], [10, 5, 7])
        self.assertEqual(resp.field_names if hasattr(resp, "field_names") else None, {})  # router adds them

    async def test_a_rename_before_the_list_refresh_keeps_the_data_under_the_old_name(self) -> None:
        self.cache_list()
        self.airtable.rename(F_AMOUNT, "Total")  # list still says "Amount"
        _res, resp = await self.rows({"selectedColumns": ["Name", "Amount"]})
        self.assertEqual(resp.fields, ["Name", "Amount"])
        self.assertEqual([r["Amount"] for r in resp.rows], [10, 5, 7])

    async def test_the_default_sort_goes_by_id_on_the_live_path(self) -> None:
        self.cache.enabled = False
        self.cache_list()  # unused: the cache is off, so no list either
        res = plan_read({"selectedColumns": [F_NAME], "defaultSort": {"field": F_NAME, "direction": "desc"}},
                        RECORD, self.airtable.field_list())
        from app.helpers import airtable_ordering as ao

        resp = await self.service.fetch_widget_rows(
            url=URL, api_key="pat", caller_email="x@x.org",
            selected_columns=[F_NAME],
            order=ao.widget_default_order(default_group=None, default_sort=res.settings["defaultSort"]),
            id_read=res.id_read,
        )
        self.assertEqual(self.airtable.calls[0]["sort"], ["-" + F_NAME])
        self.assertEqual([r["Name"] for r in resp.rows], ["C", "B", "A"])

    async def test_every_field_table_without_a_list_labels_from_field_names(self) -> None:
        self.cache.enabled = False
        res = plan_read({"filters": [{"field": F_STATUS, "operator": "eq", "value": "Open"}]}, RECORD, None)
        resp = await self.service.fetch_widget_rows(
            url=URL, api_key="pat", caller_email="x@x.org",
            filters=res.settings["filters"], id_read=res.id_read,
        )
        self.assertEqual(sorted(resp.fields), ["Amount", "Email", "Name", "Status"])
        self.assertTrue(self.airtable.calls[0]["use_field_ids"])
        self.assertEqual(self.airtable.calls[0]["formula"], f"{{{F_STATUS}}} = 'Open'")


class AggregatesByIdTests(_Base):
    async def test_metric_sum_is_the_same_before_and_after_a_rename(self) -> None:
        self.cache_list()
        before = await self.metric({"aggregation": "sum", "sumField": "Amount"})
        self.airtable.rename(F_AMOUNT, "Total")
        self.cache.store.clear()  # a fresh walk under the rename, list still old
        self.cache_list()
        after_refresh = await self.metric({"aggregation": "sum", "sumField": "Amount"},
                                          record={**RECORD, F_AMOUNT: ["Amount"]})
        self.assertEqual(before.value, 22)
        self.assertEqual(after_refresh.value, 22, "a saved name resolved through fieldNames' alias")

    async def test_metric_never_sums_zero_while_the_list_is_behind(self) -> None:
        self.cache_list()
        self.airtable.rename(F_AMOUNT, "Total")
        value = (await self.metric({"aggregation": "sum", "sumField": F_AMOUNT})).value
        self.assertEqual(value, 22)

    async def test_metric_with_both_formats_never_sums_zero_without_a_list(self) -> None:
        # One saved ID, the sum field still a name, and no list right now
        # (the schema read's failure marker lives): rows are keyed by ID.
        key = self.cache.build_key("widget_field_list", {"base_id": BASE, "table_id": TABLE})
        self.cache.store[key + self.service._SCHEMA_NEGATIVE_CACHE_SUFFIX] = {"status": "failed"}
        settings = {"aggregation": "sum", "sumField": "Amount",
                    "filters": [{"field": F_STATUS, "operator": "eq", "value": "Open"}]}
        res = await self.resolve(settings)
        self.assertIsNone(res.id_read.field_list)
        with_filter = (await self.metric(settings)).value
        self.assertNotEqual(with_filter, 0)
        self.cache_list()
        self.assertEqual((await self.metric(settings)).value, with_filter, "same number with the list")

    async def test_chart_groups_by_id_and_labels_the_group_field(self) -> None:
        self.cache_list()
        self.airtable.rename(F_STATUS, "State")
        self.cache_list()
        resp = await self.chart({"groupField": F_STATUS})
        self.assertEqual(resp.group_field, "State")
        self.assertEqual({g.label: g.value for g in resp.groups}, {"Open": 2, "Done": 1})

    async def test_drilldown_relabels_title_and_details(self) -> None:
        self.cache_list()
        self.airtable.rename(F_NAME, "Title")
        self.cache_list()
        res = await self.resolve({"drilldownTitleField": F_NAME, "drilldownFields": [F_AMOUNT]})
        resp = await self.service.fetch_widget_drilldown_cached(
            widget_type=AIRTABLE_METRIC_WIDGET_TYPE, link="d1", url=URL, api_key="pat",
            caller_email="amy@x.org", title_field=F_NAME, detail_fields=[F_AMOUNT],
            aggregation="count", id_read=res.id_read,
        )
        self.assertEqual(resp.title_field, "Title")
        self.assertEqual(resp.fields, ["Amount"])
        self.assertEqual(resp.rows[0].fields, {"Title": "A", "Amount": 10})


class EmailFilterTests(_Base):
    """F10: the email filter is checked in Python on the value read by ID."""

    async def _reuse_email_name(self) -> None:
        # The email field is renamed and a NEW field takes the name "Email",
        # holding amy's address on bob's row.
        self.airtable.rename(F_EMAIL, "Email old")
        self.airtable.add(F_NEW, "Email", {"rec2": "amy@x.org"})

    async def test_live_path_never_returns_another_person_s_row(self) -> None:
        self.cache_list()  # the list is behind: "Email" is still F_EMAIL
        await self._reuse_email_name()
        self.cache.enabled = False
        res = plan_read({"selectedColumns": ["Name"], "personalizeEnabled": True, "personalizeColumn": "Email"},
                        RECORD, FakeAirtable().field_list())  # the old list
        resp = await self.service.fetch_widget_rows(
            url=URL, api_key="pat", caller_email="amy@x.org",
            selected_columns=res.settings["selectedColumns"],
            personalize_enabled=True, personalize_column=res.settings["personalizeColumn"],
            id_read=res.id_read,
        )
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])
        self.assertEqual(resp.fields, ["Name"])
        self.assertTrue(all(set(r) == {"id", "Name"} for r in resp.rows), "email field never leaks")
        self.assertIn(F_EMAIL, self.airtable.calls[0]["fields"], "fetched for the Python check")

    async def test_the_python_check_decides_even_when_the_formula_lets_rows_through(self) -> None:
        self.airtable.apply_formula = False
        self.cache.enabled = False
        res = plan_read({"personalizeEnabled": True, "personalizeColumn": F_EMAIL}, RECORD,
                        self.airtable.field_list())
        resp = await self.service.fetch_widget_rows(
            url=URL, api_key="pat", caller_email="amy@x.org",
            personalize_enabled=True, personalize_column=F_EMAIL, id_read=res.id_read,
        )
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])

    async def test_cached_path_never_returns_another_person_s_row(self) -> None:
        self.cache_list()
        await self._reuse_email_name()
        _res, resp = await self.rows(
            {"selectedColumns": ["Name"], "personalizeEnabled": True, "personalizeColumn": "Email"}
        )
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])
        self.assertEqual(resp.fields, ["Name"])

    async def test_preview_checks_the_email_in_python_too(self) -> None:
        self.airtable.apply_formula = False
        res = plan_read({"personalizeEnabled": True, "personalizeColumn": F_EMAIL}, RECORD,
                        self.airtable.field_list())
        resp = await self.service.preview_widget_config(
            url=URL, api_key="pat", caller_email="amy@x.org", selected_columns=[F_NAME],
            personalize_enabled=True, personalize_column=F_EMAIL, id_read=res.id_read,
        )
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])
        self.assertTrue(all(set(r) == {"id", "Name"} for r in resp.rows))


class RetryTests(_Base):
    """F13's one retry and the name fallback."""

    def _resolution(self, settings: dict[str, Any]):
        res = plan_read(settings, RECORD, self.airtable.field_list())

        async def _refresh():
            self.airtable.schema_calls += 1
            return self.airtable.field_list()

        res.id_read.refresh_list = _refresh
        return res

    async def test_a_rejected_id_the_list_still_has_falls_back_to_names_once(self) -> None:
        self.cache.enabled = False
        self.airtable.reject_ids_in = {"formula"}
        res = self._resolution({"filters": [{"field": F_STATUS, "operator": "eq", "value": "Open"}]})
        with self.assertLogs("app.services.airtable_service", level=logging.WARNING) as logs:
            resp = await self.service.fetch_widget_rows(
                url=URL, api_key="pat", caller_email="x@x.org",
                filters=res.settings["filters"], id_read=res.id_read,
            )
        self.assertEqual(len(self.airtable.calls), 2)
        self.assertEqual(self.airtable.calls[1]["formula"], "{Status} = 'Open'")
        self.assertTrue(self.airtable.calls[1]["use_field_ids"], "rows stay keyed by ID")
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])
        self.assertTrue(res.id_read.names_fallback)
        self.assertTrue(any("F13" in line for line in logs.output))
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_a_second_rejection_is_a_real_error(self) -> None:
        self.cache.enabled = False
        self.airtable.reject_ids_in = {"formula"}
        self.airtable.reject_every_formula_ref = True
        res = self._resolution({"filters": [{"field": F_STATUS, "operator": "eq", "value": "Open"}]})
        with self.assertRaises(AirtableError):
            await self.service.fetch_widget_rows(
                url=URL, api_key="pat", caller_email="x@x.org",
                filters=res.settings["filters"], id_read=res.id_read,
            )
        self.assertEqual(len(self.airtable.calls), 2, "exactly one retry")
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_a_deleted_id_is_not_retried_by_name(self) -> None:
        self.cache.enabled = False
        res = self._resolution({"selectedColumns": [F_NAME, F_STATUS]})
        self.airtable.delete(F_STATUS)
        with self.assertRaises(AirtableError):
            await self.service.fetch_widget_rows(
                url=URL, api_key="pat", caller_email="x@x.org",
                selected_columns=[F_NAME, F_STATUS], id_read=res.id_read,
            )
        self.assertEqual(len(self.airtable.calls), 1)
        self.assertEqual(self.airtable.schema_calls, 1, "the fresh list decided it")

    async def test_the_walk_keeps_the_fallback_for_its_later_pages(self) -> None:
        self.airtable.records = [
            {"id": f"rec{i:03d}", "fields": {F_NAME: f"N{i}", F_STATUS: "Open"}} for i in range(150)
        ]
        self.airtable.reject_ids_in = {"formula"}
        res = self._resolution({"filters": [{"field": F_STATUS, "operator": "eq", "value": "Open"}]})
        resp = await self.service.fetch_widget_rows_cached(
            link="walk", url=URL, api_key="pat", caller_email="x@x.org",
            filters=res.settings["filters"], id_read=res.id_read,
        )
        self.assertEqual(len(resp.rows), 100)
        formulas = [c.get("formula") for c in self.airtable.calls]
        self.assertEqual(formulas, [f"{{{F_STATUS}}} = 'Open'", "{Status} = 'Open'", "{Status} = 'Open'"])


class UnknownIdTests(_Base):
    """FI-1 note 2: refresh only when the list is older than the rows."""

    async def test_a_deleted_field_in_a_cached_entry_triggers_no_schema_read(self) -> None:
        self.cache_list()
        res, _ = await self.rows({"filters": []})  # every-field Table, walked
        self.airtable.delete(F_STATUS)
        self.cache_list(read_at=datetime.now(timezone.utc) + timedelta(seconds=5))
        # The sync already dropped the deleted field from `fieldNames`.
        record = {k: v for k, v in RECORD.items() if k != F_STATUS}
        before = self.airtable.schema_calls
        for _ in range(3):
            _res, resp = await self.rows({"filters": []}, record=record)
            self.assertNotIn("Status", resp.fields)
            self.assertTrue(all(F_STATUS not in r and "Status" not in r for r in resp.rows))
        self.assertEqual(self.airtable.schema_calls, before)

    async def test_a_new_field_on_a_live_read_refreshes_the_list_once(self) -> None:
        self.cache.enabled = False
        self.airtable.add(F_NEW, "Added", {"rec1": "x"})
        res = plan_read({"filters": []}, RECORD, FakeAirtable().field_list(
            read_at=datetime.now(timezone.utc) - timedelta(hours=1)))

        async def _refresh():
            self.airtable.schema_calls += 1
            return self.airtable.field_list()

        res.id_read.refresh_list = _refresh
        resp = await self.service.fetch_widget_rows(
            url=URL, api_key="pat", caller_email="x@x.org", id_read=res.id_read,
        )
        self.assertIn("Added", resp.fields)
        self.assertEqual(self.airtable.schema_calls, 1)


class WarmKeyTests(_Base):
    async def test_the_warm_and_every_reader_build_one_key(self) -> None:
        self.cache_list()
        for widget_type, settings in (
            (AIRTABLE_WIDGET_TYPE, {"selectedColumns": ["Name"], "filters": []}),
            (AIRTABLE_METRIC_WIDGET_TYPE, {"aggregation": "sum", "sumField": "Amount"}),
            (AIRTABLE_CHART_WIDGET_TYPE, {"groupField": "Status"}),
        ):
            with self.subTest(widget_type=widget_type):
                link = f"warm-{widget_type}"
                res = await self.resolve(settings)
                rs = res.settings
                outcome = await self.service.warm_widget_cache(
                    widget_type=widget_type, link=link, url=URL, api_key="pat",
                    selected_columns=rs.get("selectedColumns") or None,
                    filters=rs.get("filters") or None,
                    personalize_enabled=False, personalize_column=None, id_read=res.id_read,
                )
                self.assertEqual(outcome, "refreshed")
                calls = len(self.airtable.calls)
                if widget_type == AIRTABLE_WIDGET_TYPE:
                    await self.rows(settings, link=link)
                elif widget_type == AIRTABLE_METRIC_WIDGET_TYPE:
                    await self.metric(settings, link=link)
                else:
                    await self.chart(settings, link=link)
                self.assertEqual(len(self.airtable.calls), calls, "the warmed entry is served")

    async def test_a_warm_view_adds_no_airtable_call(self) -> None:
        self.cache_list()
        await self.rows({"selectedColumns": ["Name"]})
        await self.metric({"aggregation": "count"})
        calls, schema = len(self.airtable.calls), self.airtable.schema_calls
        for _ in range(3):
            await self.rows({"selectedColumns": ["Name"]})
            await self.metric({"aggregation": "count"})
        self.assertEqual((len(self.airtable.calls), self.airtable.schema_calls), (calls, schema))


class IndexAndPreviewTests(_Base):
    async def test_index_rows_are_relabelled(self) -> None:
        self.airtable.rename(F_AMOUNT, "Total")
        res = plan_read({"selectedColumns": [F_NAME, F_AMOUNT]}, RECORD, self.airtable.field_list())
        full = await self.service.fetch_widget_index_rows(
            url=URL, api_key="pat", selected_columns=[F_NAME, F_AMOUNT], id_read=res.id_read,
        )
        self.assertEqual(full.fields, ["Name", "Total"])
        self.assertEqual(full.rows[0], {"id": "rec1", "Name": "A", "Total": 10})

    async def test_preview_takes_names_or_ids_and_returns_names(self) -> None:
        listed = self.airtable.field_list()
        for columns in (["Name", "Amount"], [F_NAME, F_AMOUNT], ["Name", F_AMOUNT]):
            with self.subTest(columns=columns):
                self.airtable.calls.clear()
                res = await resolve_read(
                    self.service, url=URL, api_key="pat", settings={"selectedColumns": columns},
                    field_names=None, field_list_override=(listed, "ok"), check_sync=False,
                )
                resp = await self.service.preview_widget_config(
                    url=URL, api_key="pat", caller_email="x@x.org",
                    selected_columns=res.settings["selectedColumns"], id_read=res.id_read,
                    schema_read=({}, ["Name", "Email", "Amount", "Status"], True, []),
                )
                self.assertEqual(resp.fields, ["Name", "Amount"])
                self.assertEqual(resp.rows[0], {"id": "rec1", "Name": "A", "Amount": 10})
                self.assertEqual(self.airtable.schema_calls, 0, "the schema read was passed in")

    async def test_preview_of_names_without_a_record_is_today_s_request(self) -> None:
        res = await resolve_read(
            self.service, url=URL, api_key="pat", settings={"selectedColumns": ["Name"]},
            field_names=None, field_list_override=(self.airtable.field_list(), "ok"), check_sync=False,
        )
        self.assertIsNone(res.id_read)


# ══ router: field maps, the background trigger ═════════════════════════


class RouterHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_with_field_maps_adds_names_and_ids(self) -> None:
        from app.models.airtable import AirtableWidgetRowsResponse
        from app.routers.airtable import _with_field_maps

        res = plan_read({"selectedColumns": [F_NAME], "sumField": F_AMOUNT}, RECORD, FakeAirtable().field_list())
        resp = AirtableWidgetRowsResponse(base_id=BASE, table_id=TABLE, fields=["Name"], rows=[])
        out = _with_field_maps(resp, res)
        self.assertEqual(out.field_names, {F_NAME: "Name", F_AMOUNT: "Amount"})
        self.assertEqual(out.field_ids, {"Name": F_NAME})

    async def test_name_path_has_no_field_maps(self) -> None:
        from app.models.airtable import AirtableWidgetRowsResponse
        from app.routers.airtable import _with_field_maps

        res = plan_read({"selectedColumns": ["Name"]}, None, None)
        resp = AirtableWidgetRowsResponse(base_id=BASE, table_id=TABLE, fields=["Name"])
        self.assertEqual(_with_field_maps(resp, res).model_dump(), resp.model_dump())

    def _bundle(self, field_names: Any = None) -> Any:
        return SimpleNamespace(pat="pat", component_id=7, field_names=field_names)

    async def test_schedule_only_when_a_sync_would_write(self) -> None:
        from app.routers.airtable import _schedule_field_id_sync

        tasks = mock.Mock()
        record = {F_AMOUNT: ["Amount"]}
        _schedule_field_id_sync(tasks, "w", self._bundle(record), URL,
                                plan_read({"sumField": "Amount"}, record, FakeAirtable().field_list()))
        tasks.add_task.assert_not_called()
        _schedule_field_id_sync(tasks, "w", self._bundle(None), URL,
                                plan_read({"sumField": "Amount"}, None, None))
        tasks.add_task.assert_called_once()

    async def _run_background(self, *, locked: bool, lock_free: bool = True, reindex: bool = False):
        from app.routers import airtable as router
        from app.services.airtable_field_id_sync import SyncResult

        cache = FakeCacheService(enabled=True)
        if not lock_free:
            await cache.acquire_lock("airtable:v1:field_id_sync:7")
        service = mock.Mock()
        order: list[str] = []

        async def _read(**kwargs):
            order.append("airtable")
            return FakeAirtable().field_list(), "ok"

        service.read_field_list_for_sync = _read
        db = mock.Mock()
        db.close.side_effect = lambda: order.append("close")

        def _open():
            order.append("open")
            return db

        def _sync(session, link, *, trigger, read_field_list):
            order.append("sync")
            self.assertIsNot(session, None)
            self.assertEqual(trigger.value, "background_read")
            self.assertEqual(read_field_list(BASE, TABLE, "pat", False)[1], "ok")
            self.assertEqual(read_field_list(BASE, "tblOTHER000000000", "pat", False), (None, "failed"))
            return SyncResult("renamed", written=True, labels_changed=reindex)

        queue = mock.AsyncMock()
        with mock.patch.object(router, "get_cache_service", return_value=cache), \
                mock.patch.object(router, "get_airtable_service", return_value=service), \
                mock.patch.object(router, "SessionLocalV2", side_effect=_open), \
                mock.patch.object(router, "is_edit_locked", return_value=locked), \
                mock.patch.object(router, "sync_field_ids", side_effect=_sync) as sync, \
                mock.patch.object(router, "queue_component_reindex", queue):
            await router._background_field_id_sync("w", 7, URL, "pat", True)
        return order, sync, queue, db

    async def test_background_sync_reads_the_list_before_its_session_and_pushes_the_agent(self) -> None:
        order, sync, queue, db = await self._run_background(locked=False, reindex=True)
        # The lock probe's session is closed before Airtable is called; the
        # sync's own session opens only after the list was read (no DB
        # connection held during the Airtable call).
        self.assertEqual(order, ["open", "close", "airtable", "open", "sync", "close"])
        queue.assert_awaited_once_with([7])

    async def test_background_sync_skips_under_an_edit_lock_before_any_airtable_call(self) -> None:
        order, sync, queue, _db = await self._run_background(locked=True)
        self.assertEqual(order, ["open", "close"])
        sync.assert_not_called()

    async def test_one_background_sync_per_component_at_a_time(self) -> None:
        order, sync, _queue, _db = await self._run_background(locked=False, lock_free=False)
        self.assertEqual(order, [])
        sync.assert_not_called()

    async def test_no_list_and_no_record_does_no_db_work(self) -> None:
        from app.routers import airtable as router

        service = mock.Mock()
        service.read_field_list_for_sync = mock.AsyncMock(return_value=(None, "unavailable"))
        with mock.patch.object(router, "get_cache_service", return_value=FakeCacheService(enabled=True)), \
                mock.patch.object(router, "get_airtable_service", return_value=service), \
                mock.patch.object(router, "SessionLocalV2", return_value=mock.Mock()), \
                mock.patch.object(router, "is_edit_locked", return_value=False), \
                mock.patch.object(router, "sync_field_ids") as sync:
            await router._background_field_id_sync("w", 7, URL, "pat", False)
        sync.assert_not_called()
        service.read_field_list_for_sync.assert_awaited_once()
        self.assertTrue(service.read_field_list_for_sync.await_args.kwargs["fresh"])

    async def test_a_refused_token_is_left_alone_for_an_hour(self) -> None:
        from app.routers import airtable as router

        cache = FakeCacheService(enabled=True)
        service = mock.Mock()
        service.read_field_list_for_sync = mock.AsyncMock(return_value=(None, "no_permission"))
        opened = mock.Mock(return_value=mock.Mock())
        with mock.patch.object(router, "get_cache_service", return_value=cache), \
                mock.patch.object(router, "get_airtable_service", return_value=service), \
                mock.patch.object(router, "SessionLocalV2", opened), \
                mock.patch.object(router, "is_edit_locked", return_value=False), \
                mock.patch.object(router, "sync_field_ids") as sync:
            await router._background_field_id_sync("w", 7, URL, "pat", False)
            key = router._field_id_sync_refused_key(cache, 7, "pat")
            self.assertEqual(cache.ttl_by_key[key], router._FIELD_ID_SYNC_REFUSED_SECONDS)
            cache._locks.clear()  # the 60 s lock has expired
            sessions = opened.call_count
            await router._background_field_id_sync("w", 7, URL, "pat", False)
            self.assertEqual(opened.call_count, sessions, "no DB session")
            self.assertEqual(cache._locks, {}, "no lock taken")
            service.read_field_list_for_sync.assert_awaited_once()
            # Another token, or a widget that has a record, is not held back.
            await router._background_field_id_sync("w", 7, URL, "pat2", False)
            self.assertEqual(service.read_field_list_for_sync.await_count, 2)
        sync.assert_not_called()

    async def test_a_failed_read_is_not_remembered_as_a_refusal(self) -> None:
        from app.routers import airtable as router

        cache = FakeCacheService(enabled=True)
        service = mock.Mock()
        service.read_field_list_for_sync = mock.AsyncMock(return_value=(None, "failed"))
        with mock.patch.object(router, "get_cache_service", return_value=cache), \
                mock.patch.object(router, "get_airtable_service", return_value=service), \
                mock.patch.object(router, "SessionLocalV2", return_value=mock.Mock()), \
                mock.patch.object(router, "is_edit_locked", return_value=False), \
                mock.patch.object(router, "sync_field_ids"):
            await router._background_field_id_sync("w", 7, URL, "pat", False)
        self.assertNotIn(router._field_id_sync_refused_key(cache, 7, "pat"), cache.store)

    async def test_no_reindex_when_no_label_changed(self) -> None:
        _order, _sync, queue, _db = await self._run_background(locked=False, reindex=False)
        queue.assert_not_awaited()


# ══ router, end to end (sqlite fixture, fake Airtable) ═════════════════

from tests.test_airtable_personalize import _AirtableAccessControlFixture  # noqa: E402

GRANTED = "allowed@example.com"


class RouterReadTests(_AirtableAccessControlFixture):
    def setUp(self) -> None:
        super().setUp()
        self.airtable = FakeAirtable()
        self.cache = FakeCacheService(enabled=True)
        key = self.cache.build_key("widget_field_list", {"base_id": BASE, "table_id": TABLE})
        self.cache.store[key] = {
            "field_list_v": 1, "hints": {}, "fields": self.airtable.field_list().to_cache(),
            "read_at": datetime.now(timezone.utc).isoformat(),
        }
        disabled = FakeCacheService(enabled=False)
        for patcher in (
            mock.patch("app.services.airtable_service.Api", self.airtable.api_class()),
            mock.patch("app.services.airtable_service.get_cache_service", return_value=self.cache),
            mock.patch("app.services.airtable_service.AirtableService._WALK_THROTTLE_SECONDS", 0),
            # The background sync is tested on its own: here it must not
            # open a real database session.
            mock.patch("app.routers.airtable.get_cache_service", return_value=disabled),
            mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "false", "AGENT_SYNC_TOKEN": "sync"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _widget(self, link: str, *, widget_type: str = AIRTABLE_WIDGET_TYPE, level="edit", **data) -> Any:
        data.setdefault("sourceUrl", URL)
        widget = self._seed_widget(link, widget_type=widget_type, extra_data=data)
        self._grant(email=GRANTED, node=("component", widget.id), level=level)
        return widget

    def test_rows_with_a_record_read_by_id_and_carry_the_field_maps(self) -> None:
        self._widget("r-id", selectedColumns=["Name", "Amount"], fieldNames={F_NAME: ["Name"], F_AMOUNT: ["Amount"]})
        self.airtable.rename(F_AMOUNT, "Total")  # the cached list is behind
        resp = self.client.get("/data/airtable/component/r-id/rows", headers=self._auth(GRANTED))
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["fields"], ["Name", "Amount"])
        self.assertEqual(body["rows"][0], {"id": "rec1", "Name": "A", "Amount": 10})
        self.assertEqual(body["field_names"], {F_NAME: "Name", F_AMOUNT: "Amount"})
        self.assertEqual(body["field_ids"], {"Name": F_NAME, "Amount": F_AMOUNT})
        self.assertTrue(self.airtable.calls[0]["use_field_ids"])

    def test_rows_without_a_record_are_today_s_response(self) -> None:
        self._widget("r-name", selectedColumns=["Name", "Amount"])
        body = self.client.get("/data/airtable/component/r-name/rows", headers=self._auth(GRANTED)).json()
        self.assertEqual(body["fields"], ["Name", "Amount"])
        self.assertEqual(body["field_names"], {})
        self.assertEqual(body["field_ids"], {})
        self.assertNotIn("use_field_ids", self.airtable.calls[0])

    def test_metric_and_chart_of_a_converted_widget(self) -> None:
        self._widget("m-id", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="sum",
                     sumField=F_AMOUNT, fieldNames={F_AMOUNT: ["Amount"]})
        self._widget("c-id", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS,
                     fieldNames={F_STATUS: ["Status"]})
        metric = self.client.get("/data/airtable/component/m-id/metric", headers=self._auth(GRANTED)).json()
        chart = self.client.get("/data/airtable/component/c-id/chart", headers=self._auth(GRANTED)).json()
        self.assertEqual(metric["value"], 22)
        self.assertEqual(metric["field_names"], {F_AMOUNT: "Amount"})
        self.assertEqual(chart["group_field"], "Status")
        self.assertEqual({g["label"]: g["value"] for g in chart["groups"]}, {"Open": 2, "Done": 1})

    def test_preview_reports_the_field_list_and_field_ids_enabled_from_the_setting(self) -> None:
        self._widget("p-id", selectedColumns=["Name"], fieldNames={F_NAME: ["Name"]})
        for setting, expected in (("false", False), ("true", True)):
            with self.subTest(setting=setting), mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": setting}):
                body = self.client.post(
                    "/data/airtable/component/preview",
                    json={"link": "p-id", "selectedColumns": [F_NAME, "Amount"]},
                    headers=self._auth(GRANTED),
                ).json()
                self.assertEqual(body["field_ids_enabled"], expected)
                self.assertEqual(body["field_list"][0], {"id": F_NAME, "name": "Name"})
                self.assertEqual(body["fields"], ["Name", "Amount"])
                self.assertEqual(body["rows"][0], {"id": "rec1", "Name": "A", "Amount": 10})
                self.assertEqual(body["field_names"], {F_NAME: "Name", F_AMOUNT: "Amount"})

    def test_preview_without_schema_permission_reports_no_ids(self) -> None:
        self.airtable.schema_denied = True
        self._widget("p-denied", selectedColumns=["Name"])
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true"}):
            body = self.client.post(
                "/data/airtable/component/preview", json={"link": "p-denied", "selectedColumns": ["Name"]},
                headers=self._auth(GRANTED),
            ).json()
        self.assertFalse(body["field_ids_enabled"])
        self.assertIsNone(body["field_list"])
        self.assertEqual(body["fields"], ["Name"])
        self.assertEqual(self.airtable.schema_calls, 1, "one schema read per preview, as before")

    def test_preview_writes_nothing(self) -> None:
        widget = self._widget("p-nowrite", selectedColumns=["Name"])
        from app.db_v2.models.page_content import PageContentV2

        def _content():
            db = self._session_factory()
            try:
                return db.query(PageContentV2).filter(PageContentV2.id == widget.page_content_id).first().content
            finally:
                db.close()

        before = _content()
        with mock.patch("app.routers.airtable._background_field_id_sync") as background:
            self.client.post("/data/airtable/component/preview", json={"link": "p-nowrite"},
                             headers=self._auth(GRANTED))
            self.client.post("/data/airtable/component/chart/preview",
                             json={"link": "p-nowrite", "groupField": "Status"}, headers=self._auth(GRANTED))
        background.assert_not_called()
        self.assertEqual(_content(), before)

    def test_a_view_schedules_the_background_sync_and_a_preview_does_not(self) -> None:
        self._widget("s-bg", selectedColumns=["Name"])
        with mock.patch("app.routers.airtable._background_field_id_sync") as background:
            self.client.get("/data/airtable/component/s-bg/rows", headers=self._auth(GRANTED))
        background.assert_called_once()
        self.assertEqual(background.call_args.args[0], "s-bg")

    def test_index_snapshot_reports_current_names(self) -> None:
        self._widget("x-id", level="view", selectedColumns=[F_NAME, F_AMOUNT],
                     filters=[{"field": F_STATUS, "operator": "eq", "value": "Open"}],
                     fieldNames={F_NAME: ["Name"], F_AMOUNT: ["Amount"], F_STATUS: ["Status"]})
        self.airtable.rename(F_AMOUNT, "Total")
        key = self.cache.build_key("widget_field_list", {"base_id": BASE, "table_id": TABLE})
        self.cache.store[key]["fields"] = self.airtable.field_list().to_cache()
        resp = self.client.get("/data/airtable/component/x-id/index-snapshot", headers={"X-Sync-Token": "sync"})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["selected_columns"], ["Name", "Total"])
        self.assertEqual(body["filters"][0]["field"], "Status")
        self.assertEqual(body["fields"], ["Name", "Total"])
        self.assertEqual([r["Name"] for r in body["rows"]], ["A", "C"])
        self.assertEqual(body["rows"][0]["Total"], 10)


if __name__ == "__main__":
    unittest.main()
