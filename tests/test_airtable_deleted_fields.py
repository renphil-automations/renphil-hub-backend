"""FI-4: deleted fields and the F5b token check
(plan_airtable_field_ids_2026-11-26.md §4.4, §4.7, §7).

Airtable is never called: FI-3's `FakeAirtable` (records by ID, fields
deleted, renamed or added between calls, a schema that can be refused)
stands in for it, and the D10 fake `Api` for the token check.

Also here (owner, 2026-12-01): the route-level tests the FI-3 review found
missing (`/rows/full`, `/drilldown`, the chart preview, personal context
across a rename, the email check on the F13 name fallback).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from app.helpers import airtable_field_ids as fi
from app.helpers.airtable_field_ids import MissingField
from app.services.airtable_deleted_fields import (
    FIELD_MISSING,
    confirm_deleted,
    decide,
    read_just_now,
)
from app.services.airtable_field_resolution import plan_read
from app.services.airtable_row_filter import PROGRAM_FIELD_MISSING
from app.services.gridstack_service import (
    AIRTABLE_CHART_WIDGET_TYPE,
    AIRTABLE_METRIC_WIDGET_TYPE,
    AIRTABLE_WIDGET_TYPE,
)
from tests.test_airtable_field_id_reads import (
    BASE,
    F_AMOUNT,
    F_EMAIL,
    F_NAME,
    F_NEW,
    F_STATUS,
    RECORD,
    TABLE,
    URL,
    FakeAirtable,
    _Base,
)
from tests.test_airtable_personalize import _AirtableAccessControlFixture
from tests.test_airtable_widget_cache import FakeCacheService

# plan_airtable_pat_encryption_2026-12-08.md (P2): this module runs with an
# encryption key; `TokenCheckPutNoKeyTests` re-runs TokenCheckPutTests with no key and the flag on
# (today's behaviour, tokens in clear).
from tests import _pat_keys as pat_keys  # noqa: E402

setUpModule, tearDownModule = pat_keys.module_key_fixtures()

HOUR_AGO = lambda: datetime.now(timezone.utc) - timedelta(hours=1)  # noqa: E731
MARKER = "widget_deleted_fields"


def _missing(name: str, role: str, field_id: str | None = None, active: bool = True) -> MissingField:
    return MissingField(name=name, role=role, key="k", field_id=field_id, active=active)


# ══ pure: the decision ═════════════════════════════════════════════════


class DecideTests(unittest.TestCase):
    def test_a_blocking_role_gives_field_missing(self) -> None:
        for role in (fi.ROLE_COLUMN, fi.ROLE_FILTER, fi.ROLE_SUM, fi.ROLE_COUNT,
                     fi.ROLE_GROUP_FIELD, fi.ROLE_PERSONALIZE):
            with self.subTest(role=role):
                d = decide([_missing("Amount", role, F_AMOUNT)], {F_AMOUNT})
                self.assertTrue(d.blocked)
                self.assertEqual(d.blocked_reason, FIELD_MISSING)
                self.assertEqual(d.missing_fields, ("Amount",))
                self.assertEqual(d.blocked_keys(), {"personalize_blocked": True,
                                                    "blocked_reason": FIELD_MISSING})

    def test_the_program_field_wins_and_every_field_is_listed(self) -> None:
        d = decide([_missing("Amount", fi.ROLE_COLUMN, F_AMOUNT),
                    _missing("Program", fi.ROLE_PROGRAM, F_STATUS)], {F_AMOUNT, F_STATUS})
        self.assertEqual(d.blocked_reason, PROGRAM_FIELD_MISSING)
        self.assertEqual(d.missing_fields, ("Amount", "Program"))

    def test_detail_and_title_fields_never_block(self) -> None:
        d = decide([_missing("Notes", fi.ROLE_DRILLDOWN_DETAIL, F_STATUS),
                    _missing("Name", fi.ROLE_DRILLDOWN_TITLE, F_NAME)], {F_STATUS, F_NAME})
        self.assertFalse(d.blocked)
        self.assertEqual(d.blocked_keys(), {})
        self.assertEqual(d.missing_detail_fields, ("Notes",))
        self.assertEqual(d.missing_title_field, "Name")
        self.assertEqual(d.missing_fields, ())

    def test_sort_and_group_are_ignored(self) -> None:
        d = decide([_missing("Status", fi.ROLE_SORT, F_STATUS),
                    _missing("Status", fi.ROLE_GROUP, F_STATUS)], {F_STATUS})
        self.assertEqual(d.response_keys(), {"missing_fields": [], "missing_detail_fields": [],
                                             "missing_title_field": None,
                                             "inactive_missing_fields": []})
        self.assertFalse(d.blocked)

    def test_an_inactive_reference_never_blocks_and_is_reported_apart(self) -> None:
        d = decide([_missing("Amount", fi.ROLE_SUM, F_AMOUNT, active=False),
                    _missing("Name", fi.ROLE_DRILLDOWN_TITLE, F_NAME, active=False)], {F_AMOUNT, F_NAME})
        self.assertFalse(d.blocked)
        self.assertEqual(d.inactive_missing_fields, ("Amount", "Name"))
        self.assertIsNone(d.missing_title_field)

    def test_only_confirmed_references_count(self) -> None:
        d = decide([_missing("Amount", fi.ROLE_COLUMN, F_AMOUNT),
                    _missing("Gone", fi.ROLE_COLUMN, None)], {"Gone"})
        self.assertEqual(d.missing_fields, ("Gone",))
        self.assertEqual(d.deleted_refs, frozenset({"Gone"}))

    def test_read_just_now(self) -> None:
        now = datetime.now(timezone.utc)
        lst = FakeAirtable().field_list(read_at=now - timedelta(seconds=59))
        self.assertTrue(read_just_now(lst, 60, now))
        self.assertFalse(read_just_now(FakeAirtable().field_list(read_at=now - timedelta(seconds=61)), 60, now))
        self.assertFalse(read_just_now(None, 60, now))
        naive = FakeAirtable().field_list(read_at=(now - timedelta(seconds=5)).replace(tzinfo=None))
        self.assertTrue(read_just_now(naive, 60, now))


# ══ freshness and cost (service + fake Airtable + fake cache) ══════════


class ConfirmTests(_Base):
    """`confirm_deleted`: only from a list read just now, remembered."""

    async def _confirm(self, settings: dict[str, Any], record: Any = RECORD, *, link: str | None = "w1"):
        res = await self.resolve(settings, record)
        return await confirm_deleted(
            self.service, res, url=URL, settings=settings, field_names=record, marker_link=link,
        )

    def _deleted_and_cached(self, field_id: str, *, read_at: datetime | None = None) -> None:
        self.airtable.delete(field_id)
        self.cache_list(read_at=read_at or HOUR_AGO())

    async def test_an_old_cached_list_is_confirmed_by_one_refresh(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertEqual(d.blocked_reason, FIELD_MISSING)
        self.assertEqual(d.missing_fields, ("Amount",))
        self.assertEqual(self.airtable.schema_calls, 1, "the cached list alone never blocks")

    async def test_a_list_read_just_now_needs_no_refresh(self) -> None:
        self._deleted_and_cached(F_AMOUNT, read_at=datetime.now(timezone.utc))
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertTrue(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_a_failed_refresh_blocks_nothing(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        self.airtable.schema_denied = True
        res, d = await self._confirm({"aggregation": "sum", "sumField": F_AMOUNT})
        self.assertFalse(d.blocked)
        self.assertEqual(d.response_keys()["missing_fields"], [])
        self.assertFalse([k for k in self.cache.store if MARKER in k], "a failure is not remembered")

    async def test_a_rate_limited_refresh_blocks_nothing_and_costs_no_call(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        # A recent failed read of this table (the shared marker): no call.
        key = self.cache.build_key("widget_field_list", {"base_id": BASE, "table_id": TABLE})
        self.cache.store[f"{key}{self.service._SCHEMA_NEGATIVE_CACHE_SUFFIX}"] = {"status": "failed"}
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertFalse(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_a_field_the_old_list_lacks_but_the_table_has_is_read_correctly(self) -> None:
        self.cache_list(read_at=HOUR_AGO())  # before the editor added the field
        self.airtable.add(F_NEW, "New", {"rec1": "n1"})
        record = {**RECORD, F_NEW: ["New"]}
        res, d = await self._confirm({"selectedColumns": [F_NAME, F_NEW]}, record)
        self.assertFalse(d.blocked)
        self.assertEqual(res.missing, ())
        self.assertEqual(res.id_read.labels[F_NEW], "New")
        self.assertTrue(res.id_read.refreshed, "the request's one refresh is used up")
        known = await self.service.deleted_fields_known("w1", URL)
        self.assertEqual(known, {F_NEW: False}, "'there after all' is remembered too")

    async def test_the_answer_is_remembered_so_a_blocked_widget_reads_no_schema(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        for _ in range(4):
            _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
            self.assertTrue(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 1)
        # The memory expired, but the list the refresh wrote is still under a
        # minute old: decided from it, no call.
        for key in [k for k in self.cache.store if MARKER in k]:
            del self.cache.store[key]
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertTrue(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 1)
        # Both expired: one more refresh.
        for key in [k for k in self.cache.store if MARKER in k]:
            del self.cache.store[key]
        self.cache_list(read_at=HOUR_AGO())
        await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertEqual(self.airtable.schema_calls, 2)

    async def test_the_memory_alone_saves_the_call_when_the_list_is_old(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.cache_list(read_at=HOUR_AGO())  # the list is old again, the memory lives
        for _ in range(3):
            _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
            self.assertTrue(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_no_marker_link_never_writes_the_memory(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]}, link=None)
        self.assertTrue(d.blocked)
        self.assertFalse([k for k in self.cache.store if MARKER in k])

    async def test_a_memory_for_another_table_is_ignored(self) -> None:
        await self.service.remember_deleted_fields(
            "w1", "https://airtable.com/appOTHER0000000AA/tblOTHER0000000BB", {F_AMOUNT: False})
        self._deleted_and_cached(F_AMOUNT)
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertTrue(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_a_name_no_list_places_is_deleted_only_from_a_fresh_list(self) -> None:
        self.cache_list(read_at=HOUR_AGO())
        _res, d = await self._confirm({"selectedColumns": ["Name", "Gone"]})
        self.assertEqual(d.missing_fields, ("Gone",))
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_a_name_in_another_case_is_not_missing(self) -> None:
        self.cache_list(read_at=HOUR_AGO())
        res, d = await self._confirm({"selectedColumns": ["name"]})
        self.assertEqual(res.missing, ())
        self.assertFalse(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_the_name_path_reads_no_list_and_blocks_nothing(self) -> None:
        self.airtable.delete(F_AMOUNT)
        self.cache_list(read_at=HOUR_AGO())
        res, d = await self._confirm({"selectedColumns": ["Name", "Amount"]}, record=None)
        self.assertFalse(res.by_id)
        self.assertFalse(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_ids_whose_token_lost_the_permission_are_not_blocked_without_any_list(self) -> None:
        # Nobody has read this table's list: nothing can confirm a deletion.
        self.airtable.delete(F_AMOUNT)
        self.airtable.schema_denied = True  # no cached list, the live read refused
        res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertTrue(res.by_id)
        self.assertIsNone(res.id_read.field_list)
        self.assertFalse(d.blocked)

    # ── FI-4 review: a deleted field is a fact of the table ────────────

    def _memory_key(self, link: str = "w1") -> str:
        return self.cache.build_key(MARKER, {"link": link})

    async def test_another_token_s_fresh_list_blocks_a_widget_whose_token_is_refused(self) -> None:
        # The widget's own token lost the permission; another token (or the
        # job) read the table's list a moment ago and it lacks the field.
        self._deleted_and_cached(F_AMOUNT, read_at=datetime.now(timezone.utc))
        self.airtable.schema_denied = True
        _res, d = await self._confirm({"aggregation": "sum", "sumField": F_AMOUNT})
        self.assertEqual(d.blocked_reason, FIELD_MISSING)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_a_confirmed_deletion_outlives_the_minute_and_a_refused_refresh(self) -> None:
        self._deleted_and_cached(F_AMOUNT, read_at=datetime.now(timezone.utc))
        self.airtable.schema_denied = True
        await self._confirm({"aggregation": "sum", "sumField": F_AMOUNT})
        self.assertEqual(self.cache.ttl_by_key[self._memory_key()], 21_600)
        # The list is old again and the widget's own refresh is refused: the
        # deletion stays confirmed (no flip back to a sum of 0).
        self.cache_list(read_at=HOUR_AGO())
        for _ in range(3):
            _res, d = await self._confirm({"aggregation": "sum", "sumField": F_AMOUNT})
            self.assertTrue(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_a_failed_refresh_keeps_what_was_confirmed_and_adds_nothing(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        # A second field goes; the list can't be read any more. Amount was
        # confirmed and stays; Status can't be confirmed and doesn't block.
        self._deleted_and_cached(F_STATUS)
        self.airtable.schema_denied = True
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT, F_STATUS]})
        self.assertEqual(d.missing_fields, ("Amount",))

    async def test_deleted_is_remembered_for_hours_and_there_after_all_for_a_minute(self) -> None:
        self.cache_list(read_at=HOUR_AGO())
        self.airtable.add(F_NEW, "New", {"rec1": "n1"})
        self.airtable.delete(F_AMOUNT)
        record = {**RECORD, F_NEW: ["New"]}
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_NEW, F_AMOUNT]}, record)
        self.assertEqual(d.missing_fields, ("Amount",))
        entry = self.cache.store[self._memory_key()]
        now = datetime.now(timezone.utc)
        gone = datetime.fromisoformat(entry["refs"][F_AMOUNT]["until"]) - now
        there = datetime.fromisoformat(entry["refs"][F_NEW]["until"]) - now
        self.assertGreater(gone, timedelta(hours=5))
        self.assertLessEqual(there, timedelta(seconds=60))
        # Once its minute has passed, "there after all" is no longer known,
        # while the deletion still is.
        entry["refs"][F_NEW]["until"] = (now - timedelta(seconds=1)).isoformat()
        self.assertEqual(await self.service.deleted_fields_known("w1", URL), {F_AMOUNT: True})

    async def test_only_there_after_all_keeps_the_short_lifetime(self) -> None:
        self.cache_list(read_at=HOUR_AGO())
        self.airtable.add(F_NEW, "New", {"rec1": "n1"})
        await self._confirm({"selectedColumns": [F_NAME, F_NEW]}, {**RECORD, F_NEW: ["New"]})
        self.assertEqual(self.cache.ttl_by_key[self._memory_key()], 60)

    async def test_a_newer_list_read_just_now_renews_the_answer_once(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        first = self.cache.store[self._memory_key()]
        # The job reads the table again: a newer list, still without it.
        newer = datetime.now(timezone.utc) + timedelta(seconds=5)
        self.cache_list(read_at=newer)
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertTrue(d.blocked)
        renewed = self.cache.store[self._memory_key()]
        self.assertIsNot(renewed, first)
        self.assertEqual(datetime.fromisoformat(renewed["checked_at"]), newer)
        # The same list again: nothing is written.
        await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertIs(self.cache.store[self._memory_key()], renewed)
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_a_field_any_list_has_again_is_no_longer_blocked(self) -> None:
        self._deleted_and_cached(F_AMOUNT)
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertTrue(d.blocked)
        # Restored from Airtable's trash; the next list read shows it.
        self.airtable.add(F_AMOUNT, "Amount", {})
        self.cache_list(read_at=HOUR_AGO())
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertFalse(d.blocked)

    async def _walk_a_sum_metric(self):
        res = await self.resolve({"aggregation": "sum", "sumField": F_AMOUNT})
        await self.service.fetch_widget_metric_cached(
            link="m1", url=URL, api_key="pat", caller_email="amy@x.org",
            aggregation="sum", sum_field=F_AMOUNT, id_read=res.id_read,
        )
        return res

    async def test_the_walk_s_probe_records_a_deleted_field(self) -> None:
        self.cache_list(read_at=HOUR_AGO())  # the list still has the field
        self.airtable.delete(F_AMOUNT)
        res = await self._walk_a_sum_metric()
        self.assertEqual(res.id_read.deleted_ids, {F_AMOUNT})
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_the_walk_s_probe_records_only_what_the_fresh_list_lacks(self) -> None:
        # Airtable refuses the ID although the table still has the field:
        # the 422 alone proves nothing, the fresh list decides.
        self.cache_list(read_at=HOUR_AGO())
        self.airtable.reject_ids_in = {"fields"}
        res = await self._walk_a_sum_metric()
        self.assertEqual(res.id_read.deleted_ids, set())
        self.assertEqual(self.airtable.schema_calls, 1)

    async def test_the_cache_off_blocks_nothing(self) -> None:
        self.airtable.delete(F_AMOUNT)
        self.cache.enabled = False
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertFalse(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)

    async def test_no_missing_reference_costs_nothing(self) -> None:
        self.cache_list(read_at=HOUR_AGO())
        _res, d = await self._confirm({"selectedColumns": [F_NAME, F_AMOUNT]})
        self.assertFalse(d.blocked)
        self.assertEqual(self.airtable.schema_calls, 0)
        self.assertFalse([k for k in self.cache.store if MARKER in k])


class NameFallbackEmailTests(_Base):
    """FI-3 review gap: the F10 Python check on the F13 name fallback."""

    async def test_the_name_fallback_never_returns_another_person_s_row(self) -> None:
        self.cache.enabled = False
        old = self.airtable.field_list()
        # The email field is renamed and a NEW field takes the name "Email"
        # holding amy's address on bob's row; Airtable refuses IDs in
        # formulas, so the request falls back to names.
        self.airtable.rename(F_EMAIL, "Email old")
        self.airtable.add(F_NEW, "Email", {"rec2": "amy@x.org"})
        self.airtable.reject_ids_in = {"formula"}
        res = plan_read({"selectedColumns": [F_NAME], "personalizeEnabled": True,
                         "personalizeColumn": F_EMAIL}, RECORD, old)

        async def _refresh():
            self.airtable.schema_calls += 1
            return self.airtable.field_list()

        res.id_read.refresh_list = _refresh
        resp = await self.service.fetch_widget_rows(
            url=URL, api_key="pat", caller_email="amy@x.org", selected_columns=[F_NAME],
            personalize_enabled=True, personalize_column=F_EMAIL, id_read=res.id_read,
        )
        self.assertTrue(res.id_read.names_fallback)
        self.assertIn("{Email old}", self.airtable.calls[1]["formula"])
        self.assertEqual([r["Name"] for r in resp.rows], ["A", "C"])


# ══ routes, end to end (sqlite fixture, fake Airtable) ═════════════════

GRANTED = "allowed@example.com"


class _RouterBase(_AirtableAccessControlFixture):
    def setUp(self) -> None:
        super().setUp()
        self.airtable = FakeAirtable()
        self.cache = FakeCacheService(enabled=True)
        self.cache_list(read_at=HOUR_AGO())
        disabled = FakeCacheService(enabled=False)
        for patcher in (
            mock.patch("app.services.airtable_service.Api", self.airtable.api_class()),
            mock.patch("app.services.airtable_service.get_cache_service", return_value=self.cache),
            mock.patch("app.services.airtable_service.AirtableService._WALK_THROTTLE_SECONDS", 0),
            # The background sync is tested elsewhere: no real DB session.
            mock.patch("app.routers.airtable.get_cache_service", return_value=disabled),
            mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "false", "AGENT_SYNC_TOKEN": "sync"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cache_list(self, read_at: datetime | None = None) -> None:
        key = self.cache.build_key("widget_field_list", {"base_id": BASE, "table_id": TABLE})
        self.cache.store[key] = {
            "field_list_v": 1, "hints": {}, "fields": self.airtable.field_list().to_cache(),
            "read_at": (read_at or datetime.now(timezone.utc)).isoformat(),
        }

    def delete(self, *field_ids: str) -> None:
        """Delete in Airtable, and let the shared cache catch up (an hour-old
        read time: not fresh enough to decide anything on its own)."""
        for field_id in field_ids:
            self.airtable.delete(field_id)
        self.cache_list(read_at=HOUR_AGO())

    def _widget(self, link: str, *, widget_type: str = AIRTABLE_WIDGET_TYPE, level="edit", **data) -> Any:
        data.setdefault("sourceUrl", URL)
        data.setdefault("fieldNames", dict(RECORD))
        widget = self._seed_widget(link, widget_type=widget_type, extra_data=data)
        self._grant(email=GRANTED, node=("component", widget.id), level=level)
        return widget

    def get(self, path: str):
        return self.client.get(f"/data/airtable/component/{path}", headers=self._auth(GRANTED))

    def markers(self) -> list[str]:
        return [k for k in self.cache.store if MARKER in k]

    def assert_blocked(self, body: dict, reason: str = FIELD_MISSING) -> None:
        # The 512c003 frontend shows a blocked widget from this flag alone.
        self.assertTrue(body["personalize_blocked"], body)
        self.assertEqual(body["blocked_reason"], reason)


class BlockedRouteTests(_RouterBase):
    def test_rows_blocked_before_any_records_read(self) -> None:
        self._widget("d-rows", selectedColumns=[F_NAME, F_AMOUNT])
        self.delete(F_AMOUNT)
        body = self.get("d-rows/rows").json()
        self.assert_blocked(body)
        self.assertEqual(body["missing_fields"], ["Amount"])
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["fields"], ["Name"], "no deleted column, no fldXXX")
        self.assertEqual(self.airtable.calls, [], "no walk for a blocked widget")
        self.assertEqual(self.airtable.schema_calls, 1)

    def test_a_blocked_widget_costs_no_schema_read_per_view(self) -> None:
        self._widget("d-cost", selectedColumns=[F_NAME, F_AMOUNT])
        self.delete(F_AMOUNT)
        for _ in range(4):
            self.assert_blocked(self.get("d-cost/rows").json())
            # The list ages; the memory is what keeps the next view free.
            self.cache_list(read_at=HOUR_AGO())
        self.assertEqual(self.airtable.schema_calls, 1)
        self.assertEqual(self.airtable.calls, [])

    def test_full_rows_blocked(self) -> None:
        self._widget("d-full", selectedColumns=[F_NAME, F_AMOUNT], viewerControlsEnabled=True)
        self.delete(F_AMOUNT)
        body = self.get("d-full/rows/full").json()
        self.assert_blocked(body)
        self.assertTrue(body["available"])
        self.assertEqual(body["rows"], [])
        self.assertEqual(body["missing_fields"], ["Amount"])

    def test_metric_blocked_by_its_sum_field(self) -> None:
        self._widget("d-metric", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="sum", sumField=F_AMOUNT)
        self.delete(F_AMOUNT)
        body = self.get("d-metric/metric").json()
        self.assert_blocked(body)
        self.assertIsNone(body["value"])
        self.assertEqual(body["missing_fields"], ["Amount"])

    def test_a_filter_field_blocks(self) -> None:
        self._widget("d-filter", widget_type=AIRTABLE_METRIC_WIDGET_TYPE,
                     filters=[{"field": F_STATUS, "operator": "eq", "value": "Open"}])
        self.delete(F_STATUS)
        body = self.get("d-filter/metric").json()
        self.assert_blocked(body)
        self.assertEqual(body["missing_fields"], ["Status"])

    def test_chart_blocked_by_its_group_field(self) -> None:
        self._widget("d-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS)
        self.delete(F_STATUS)
        body = self.get("d-chart/chart").json()
        self.assert_blocked(body)
        self.assertEqual(body["groups"], [])
        self.assertEqual(body["group_field"], "")
        self.assertEqual(body["missing_fields"], ["Status"])

    def test_the_program_field_keeps_its_reason(self) -> None:
        self._widget("d-prog", selectedColumns=[F_NAME, F_AMOUNT],
                     programFilterEnabled=True, programFilterColumn=F_STATUS)
        self.delete(F_AMOUNT, F_STATUS)
        body = self.get("d-prog/rows").json()
        self.assert_blocked(body, PROGRAM_FIELD_MISSING)
        self.assertEqual(sorted(body["missing_fields"]), ["Amount", "Status"])

    def test_inactive_references_never_block(self) -> None:
        # Count with a deleted sum field, and the email filter off with a
        # deleted email field.
        self._widget("d-inactive", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="count",
                     sumField=F_AMOUNT, personalizeEnabled=False, personalizeColumn=F_EMAIL)
        self.delete(F_AMOUNT, F_EMAIL)
        body = self.get("d-inactive/metric").json()
        self.assertFalse(body["personalize_blocked"], body)
        self.assertEqual(body["value"], 3)
        self.assertEqual(sorted(body["inactive_missing_fields"]), ["Amount", "Email"])
        self.assertEqual(body["missing_fields"], [])

    def test_a_deleted_default_sort_or_group_is_ignored(self) -> None:
        self._widget("d-sort", selectedColumns=[F_NAME],
                     defaultSort={"field": F_STATUS, "direction": "asc"},
                     defaultGroup={"field": F_STATUS, "direction": "asc"})
        self.delete(F_STATUS)
        resp = self.get("d-sort/rows")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertFalse(body["personalize_blocked"])
        self.assertEqual([r["Name"] for r in body["rows"]], ["A", "B", "C"])
        self.assertEqual(body["missing_fields"], [])
        self.assertEqual(self.airtable.schema_calls, 0, "nothing to confirm")

    def test_a_failed_list_read_blocks_nothing(self) -> None:
        self._widget("d-fail", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="sum", sumField=F_AMOUNT)
        self.delete(F_AMOUNT)
        self.airtable.schema_denied = True
        body = self.get("d-fail/metric").json()
        self.assertFalse(body["personalize_blocked"], body)
        self.assertEqual(body["missing_fields"], [])
        self.assertEqual(self.markers(), [])

    def test_a_deletion_the_cached_list_does_not_show_is_caught_by_the_read(self) -> None:
        # The cached list still has the field (read before the deletion):
        # nothing looks missing, the walk gets Airtable's 422, the fresh list
        # confirms it (backstop), and the answer is remembered.
        self._widget("d-late", selectedColumns=[F_NAME, F_AMOUNT])
        self.airtable.delete(F_AMOUNT)
        body = self.get("d-late/rows").json()
        self.assert_blocked(body)
        self.assertEqual(body["missing_fields"], ["Amount"])
        self.assertEqual(self.airtable.schema_calls, 1)
        calls = len(self.airtable.calls)
        self.assert_blocked(self.get("d-late/rows").json())
        self.assertEqual(self.airtable.schema_calls, 1, "remembered: no schema read")
        self.assertEqual(len(self.airtable.calls), calls, "and no records read")

    # ── FI-4 review: fields a Metric or Chart walk never names ─────────

    def test_a_metric_s_deleted_sum_field_is_found_by_the_walk(self) -> None:
        # The cached list still has the field and the walk sends no
        # `fields[]`, so Airtable rejects nothing: before the probe the
        # Metric showed 0 until the list cache expired.
        self._widget("p-metric", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="sum", sumField=F_AMOUNT)
        self.airtable.delete(F_AMOUNT)
        body = self.get("p-metric/metric").json()
        self.assert_blocked(body)
        self.assertIsNone(body["value"])
        self.assertEqual(body["missing_fields"], ["Amount"])
        self.assertEqual(self.airtable.schema_calls, 1)
        calls = len(self.airtable.calls)
        self.assert_blocked(self.get("p-metric/metric").json())
        self.assertEqual(self.airtable.schema_calls, 1, "remembered: no schema read")
        self.assertEqual(len(self.airtable.calls), calls, "and no records read")

    def test_a_chart_s_deleted_group_field_is_found_by_the_walk(self) -> None:
        self._widget("p-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS)
        self.airtable.delete(F_STATUS)
        body = self.get("p-chart/chart").json()
        self.assert_blocked(body)
        self.assertEqual(body["groups"], [])
        self.assertEqual(body["missing_fields"], ["Status"])

    def test_a_deleted_detail_field_found_by_the_walk_never_blocks(self) -> None:
        self._widget("p-detail", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="count",
                     clickAction="modal", drilldownTitleField=F_NAME, drilldownFields=[F_STATUS, F_AMOUNT])
        self.airtable.delete(F_STATUS)
        first = self.get("p-detail/metric").json()
        self.assertFalse(first["personalize_blocked"], first)
        self.assertEqual(first["value"], 3)
        # The probe's refresh rewrote the shared list: the next view reports it.
        second = self.get("p-detail/metric").json()
        self.assertFalse(second["personalize_blocked"], second)
        self.assertEqual(second["value"], 3)
        self.assertEqual(second["missing_detail_fields"], ["Status"])

    def test_the_probe_leaves_out_a_field_the_list_already_lacks(self) -> None:
        # A deleted detail field never blocks, so the widget keeps walking:
        # each walk must not ask about it again (a 422 and a schema read
        # per walk, for something already known).
        self._widget("p-known", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="count",
                     clickAction="modal", drilldownTitleField=F_NAME, drilldownFields=[F_STATUS, F_AMOUNT])
        self.delete(F_STATUS)
        body = self.get("p-known/metric").json()
        self.assertEqual(body["value"], 3)
        self.assertEqual(body["missing_detail_fields"], ["Status"])
        self.assertEqual(sorted(self.airtable.calls[-1]["fields"]), sorted([F_NAME, F_AMOUNT]))
        self.assertEqual(self.airtable.schema_calls, 1)

    def test_the_probe_costs_one_call_per_walk_and_none_per_view(self) -> None:
        self._widget("p-cost", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="sum", sumField=F_AMOUNT)
        self.assertEqual(self.get("p-cost/metric").json()["value"], 22)
        self.assertEqual(len(self.airtable.calls), 2, "the walk and its one probe")
        probe = self.airtable.calls[1]
        self.assertEqual(probe["fields"], [F_AMOUNT])
        self.assertEqual(probe["max_records"], 1)
        self.assertEqual(self.get("p-cost/metric").json()["value"], 22)
        self.assertEqual(len(self.airtable.calls), 2, "a cached view asks nothing")
        self.assertEqual(self.airtable.schema_calls, 0)

    def test_a_table_walk_that_names_its_columns_is_not_probed(self) -> None:
        self._widget("p-table", selectedColumns=[F_NAME, F_AMOUNT])
        self.assertEqual(len(self.get("p-table/rows").json()["rows"]), 3)
        self.assertEqual(len(self.airtable.calls), 1)

    def test_an_id_the_probe_rejects_but_the_list_still_has_is_not_deleted(self) -> None:
        self._widget("p-kept", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="sum", sumField=F_AMOUNT)
        self.airtable.reject_ids_in = {"fields"}
        body = self.get("p-kept/metric").json()
        self.assertFalse(body["personalize_blocked"], body)
        self.assertEqual(body["value"], 22)
        self.assertEqual(body["missing_fields"], [])

    def test_index_snapshot_labels_from_the_list_it_finally_used(self) -> None:
        # The cached list is from before a rename AND before a new field the
        # widget shows: the new field looks missing, the list is read again,
        # and every label must come from that fresh list (before the fix the
        # renamed column went into the walk by its old name).
        self._widget("s-labels", level="view", selectedColumns=[F_NAME, F_STATUS, F_NEW],
                     fieldNames={**RECORD, F_NEW: ["New"]})
        self.airtable.rename(F_STATUS, "State")
        self.airtable.add(F_NEW, "New", {"rec1": "n1"})
        resp = self.client.get("/data/airtable/component/s-labels/index-snapshot",
                               headers={"X-Sync-Token": "sync"})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["available"], body)
        self.assertEqual(body["fields"], ["Name", "State", "New"])
        self.assertEqual(body["selected_columns"], ["Name", "State", "New"])
        first = {k: v for k, v in body["rows"][0].items() if k != "id"}
        self.assertEqual(first, {"Name": "A", "State": "Open", "New": "n1"})
        for call in self.airtable.calls:
            self.assertTrue(all(fi.is_field_id(f) for f in call.get("fields") or []), call)

    def test_index_snapshot_returns_no_rows_and_stays_available(self) -> None:
        self._widget("d-snap", level="view", selectedColumns=[F_NAME, F_AMOUNT])
        self.delete(F_AMOUNT)
        resp = self.client.get("/data/airtable/component/d-snap/index-snapshot",
                               headers={"X-Sync-Token": "sync"})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["available"], "False would make the Agent keep its old rows")
        self.assertEqual(body["rows"], [])
        self.assertFalse(body["row_data_included"])
        self.assertEqual(body["reason"], FIELD_MISSING)
        self.assertEqual(self.airtable.calls, [])

    def _agent_headers(self, email: str) -> dict:
        payload = json.dumps({"v": 1, "iat": int(time.time()), "email": email, "roles": []},
                             separators=(",", ":")).encode("utf-8")
        encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        signature = hmac.new(b"sync", b"renphil-airtable-personal-v1:" + encoded.encode("ascii"),
                             hashlib.sha256).hexdigest()
        return {"X-Sync-Token": "sync", "X-RenPhil-Agent-Context": encoded,
                "X-RenPhil-Agent-Signature": signature}

    def _personal(self) -> dict:
        resp = self.client.get("/data/airtable/personal-context", headers=self._agent_headers(GRANTED))
        self.assertEqual(resp.status_code, 200, resp.text)
        return {s["component_link"]: s for s in resp.json()["sources"]}

    def test_personal_context_returns_no_rows_for_a_blocked_widget(self) -> None:
        self._widget("d-pc", level="view", selectedColumns=[F_NAME, F_AMOUNT],
                     personalizeEnabled=True, personalizeColumn=F_EMAIL)
        self.delete(F_AMOUNT)
        source = self._personal()["d-pc"]
        self.assertFalse(source["available"])
        self.assertEqual(source["rows"], [])
        self.assertEqual(source["reason"], FIELD_MISSING)

    def test_personal_context_across_a_rename(self) -> None:
        self._widget("r-pc", level="view", selectedColumns=[F_NAME, F_AMOUNT],
                     personalizeEnabled=True, personalizeColumn=F_EMAIL)
        self.airtable.records[0]["fields"][F_EMAIL] = GRANTED
        self.airtable.rename(F_AMOUNT, "Total")
        self.cache_list()
        source = self._personal()["r-pc"]
        self.assertTrue(source["available"], source)
        self.assertEqual(source["rows"], [{"Name": "A", "Total": 10}])


class ClickThroughTests(_RouterBase):
    def _metric(self, link: str, **data) -> None:
        self._widget(link, widget_type=AIRTABLE_METRIC_WIDGET_TYPE, aggregation="count",
                     clickAction="modal", drilldownTitleField=F_NAME,
                     drilldownFields=[F_STATUS, F_AMOUNT], **data)

    def test_a_deleted_detail_field_keeps_the_number_and_drops_its_line(self) -> None:
        self._metric("d-detail")
        self.delete(F_STATUS)
        metric = self.get("d-detail/metric").json()
        self.assertFalse(metric["personalize_blocked"], metric)
        self.assertEqual(metric["value"], 3)
        self.assertEqual(metric["missing_detail_fields"], ["Status"])
        drill = self.get("d-detail/drilldown")
        self.assertEqual(drill.status_code, 200, drill.text)
        body = drill.json()
        self.assertEqual(body["fields"], ["Amount"])
        self.assertEqual(body["missing_detail_fields"], ["Status"])
        for row in body["rows"]:
            self.assertFalse([k for k in row["fields"] if k == "Status" or fi.is_field_id(k)], row)

    def test_a_deleted_title_field_turns_the_click_through_off(self) -> None:
        self._metric("d-title")
        self.delete(F_NAME)
        metric = self.get("d-title/metric").json()
        self.assertFalse(metric["personalize_blocked"], metric)
        self.assertEqual(metric["value"], 3)
        self.assertEqual(metric["missing_title_field"], "Name")
        drill = self.get("d-title/drilldown")
        self.assertEqual(drill.status_code, 400, drill.text)
        self.assertEqual(drill.json()["detail"], "This widget does not have a drill-down modal enabled")

    def test_chart_carries_the_click_through_keys_too(self) -> None:
        self._widget("d-chart-detail", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS,
                     clickAction="modal", drilldownTitleField=F_NAME, drilldownFields=[F_AMOUNT])
        self.delete(F_AMOUNT)
        chart = self.get("d-chart-detail/chart").json()
        self.assertFalse(chart["personalize_blocked"])
        self.assertEqual(chart["missing_detail_fields"], ["Amount"])
        self.assertEqual({g["label"]: g["value"] for g in chart["groups"]}, {"Open": 2, "Done": 1})

    def test_drilldown_route_across_a_rename(self) -> None:
        self._metric("r-drill")
        self.airtable.rename(F_STATUS, "State")
        self.cache_list()
        body = self.get("r-drill/drilldown").json()
        self.assertEqual(body["title_field"], "Name")
        self.assertEqual(body["fields"], ["State", "Amount"])
        self.assertEqual(body["rows"][0]["fields"], {"Name": "A", "State": "Open", "Amount": 10})
        self.assertEqual(body["missing_detail_fields"], [])


class PreviewTests(_RouterBase):
    def test_editor_preview_reports_from_its_own_list_and_writes_nothing(self) -> None:
        self._widget("p-del", selectedColumns=[F_NAME, F_AMOUNT])
        self.airtable.delete(F_AMOUNT)  # the cached list still has it
        resp = self.client.post("/data/airtable/component/preview",
                                json={"link": "p-del", "selectedColumns": [F_NAME, F_AMOUNT]},
                                headers=self._auth(GRANTED))
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assert_blocked(body)
        self.assertEqual(body["missing_fields"], ["Amount"])
        self.assertEqual(body["fields"], ["Name"])
        self.assertEqual([f["name"] for f in body["field_list"]], ["Name", "Email", "Status"])
        self.assertEqual(self.airtable.schema_calls, 1, "its one schema read, nothing more")
        self.assertEqual(self.airtable.calls, [])
        self.assertEqual(self.markers(), [], "previews never write")

    def test_chart_preview_confirms_with_one_refresh_and_writes_nothing(self) -> None:
        self._widget("p-chart", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS)
        self.delete(F_STATUS)
        resp = self.client.post("/data/airtable/component/chart/preview",
                                json={"link": "p-chart", "groupField": F_STATUS},
                                headers=self._auth(GRANTED))
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assert_blocked(body)
        self.assertEqual(body["missing_fields"], ["Status"])
        self.assertNotIn("field_ids_enabled", body, "removed (FI-3 review item 2)")
        self.assertEqual(self.airtable.schema_calls, 1)
        self.assertEqual(self.markers(), [])

    def test_chart_preview_uses_the_chart_s_cached_entry(self) -> None:
        self._widget("p-key", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS)
        self.cache_list()
        chart = self.get("p-key/chart").json()
        calls = len(self.airtable.calls)
        body = self.client.post("/data/airtable/component/chart/preview",
                                json={"link": "p-key", "groupField": F_STATUS},
                                headers=self._auth(GRANTED)).json()
        self.assertEqual(len(self.airtable.calls), calls, "answered from /chart's entry")
        self.assertFalse(body["partial"])
        self.assertEqual(body["groups"], chart["groups"])

    def test_chart_preview_live_branch_checks_the_email_in_python(self) -> None:
        self._widget("p-email", widget_type=AIRTABLE_CHART_WIDGET_TYPE, groupField=F_STATUS)
        self.cache_list()
        self.cache.enabled = False  # no cached entry: the live, capped read
        self.airtable.apply_formula = False  # the formula lets every row through
        self.airtable.records[0]["fields"][F_EMAIL] = GRANTED
        body = self.client.post(
            "/data/airtable/component/chart/preview",
            json={"link": "p-email", "groupField": F_STATUS, "personalizeEnabled": True,
                  "personalizeColumn": F_EMAIL},
            headers=self._auth(GRANTED),
        ).json()
        self.assertTrue(body["partial"])
        self.assertEqual({g["label"]: g["value"] for g in body["groups"]}, {"Open": 1})


class RenameRouteTests(_RouterBase):
    def test_full_rows_route_across_a_rename(self) -> None:
        self._widget("r-full", selectedColumns=[F_NAME, F_AMOUNT], viewerControlsEnabled=True)
        self.airtable.rename(F_AMOUNT, "Total")
        self.cache_list()
        body = self.get("r-full/rows/full").json()
        self.assertTrue(body["available"], body)
        self.assertEqual(body["fields"], ["Name", "Total"])
        self.assertEqual(body["rows"][0], {"id": "rec1", "Name": "A", "Total": 10})
        self.assertEqual(body["field_ids"], {"Name": F_NAME, "Total": F_AMOUNT})
        self.assertEqual(body["missing_fields"], [])


# ══ F5b: a token saved from now on (config PUT) ════════════════════════

from tests.test_airtable_program_filter_preview import (  # noqa: E402
    FAKE_URL,
    ComponentV2,
    _ScopedFixture,
    _raw_component_data,
    make_schema_check_api,
)

TOKEN_MESSAGE = "This Airtable token needs the schema.bases:read permission"


class TokenCheckPutTests(_ScopedFixture):
    LINK = "fi4-f5b"

    def setUp(self) -> None:
        super().setUp()
        warm = mock.patch("app.routers.airtable._warm_after_config_save")
        warm.start()
        self.addCleanup(warm.stop)
        self.sync_read = mock.AsyncMock(return_value=(None, "cache_disabled"))
        reader = mock.patch(
            "app.services.airtable_service.AirtableService.read_field_list_for_sync", new=self.sync_read
        )
        reader.start()
        self.addCleanup(reader.stop)
        self.component = self._seed_widget(self.LINK)
        self.admin_auth = self._auth(self.ADMIN, roles=["Hub Admin"])
        lock = self.client.put(f"/v2/tabs/{self.root['documentId']}/lock", json={}, headers=self.admin_auth)
        self.edit_token = lock.json()["data"]["lock_token"]

    def _stored(self) -> dict:
        self.db.expire_all()
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        return dict(_raw_component_data(self.db, component))

    def _put(self, body: dict, outcome: str = "ok"):
        calls: list = []
        with mock.patch("app.services.airtable_service.Api", make_schema_check_api(outcome, calls)), \
                mock.patch("app.services.airtable_service.get_cache_service", return_value=FakeCacheService()):
            resp = self.client.put(f"/data/airtable/component/{self.LINK}/config", json=body,
                                   headers={**self.admin_auth, "X-Edit-Tokens": self.edit_token})
        return resp, calls

    def test_a_new_token_that_cannot_read_the_schema_is_rejected(self) -> None:
        for outcome in ("403", "401", "404"):
            with self.subTest(outcome=outcome):
                before = self._stored()
                resp, calls = self._put({"pat": "new-pat"}, outcome)
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertTrue(resp.json()["detail"].startswith(TOKEN_MESSAGE), resp.text)
                self.assertNotIn("—", resp.json()["detail"])
                self.assertEqual(calls, [("new-pat", "appFAKE00000000AA")])
                self.assertEqual(self._stored(), before, "nothing written")

    def test_a_first_token_is_checked_too(self) -> None:
        self.assertEqual(self._put({"pat": None})[0].status_code, 200)
        resp, calls = self._put({"pat": "first-pat", "sourceUrl": FAKE_URL}, "403")
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(calls, [("first-pat", "appFAKE00000000AA")])

    def test_a_new_token_that_reads_the_schema_is_saved_and_read_live_by_the_sync(self) -> None:
        resp, calls = self._put({"pat": "good-pat"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(calls, [("good-pat", "appFAKE00000000AA")])
        pat_keys.assert_stored_token(self, self._stored()["pat"], "good-pat")
        self.assertTrue(self.sync_read.call_args.kwargs["token_changed"], "FI-2's token change kept")

    def test_could_not_check_saves_the_token_while_the_program_filter_is_off(self) -> None:
        for outcome in ("network", "500"):
            with self.subTest(outcome=outcome):
                resp, calls = self._put({"pat": f"pat-{outcome}"}, outcome)
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(len(calls), 1)
                pat_keys.assert_stored_token(self, self._stored()["pat"], f"pat-{outcome}")

    def test_could_not_check_is_400_while_the_program_filter_is_on(self) -> None:
        on = {"programFilterEnabled": True, "programFilterColumn": "Program"}
        self.assertEqual(self._put(on)[0].status_code, 200)
        before = self._stored()
        resp, calls = self._put({"pat": "pat-net"}, "network")
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertTrue(resp.json()["detail"].startswith("Couldn't check this component's Airtable token"))
        self.assertEqual(self._stored(), before)

    def test_one_metadata_read_when_d10_and_f5b_both_apply(self) -> None:
        resp, calls = self._put({"programFilterEnabled": True, "programFilterColumn": "Program",
                                 "pat": "both-pat"}, "403")
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertTrue(resp.json()["detail"].startswith("This component's Airtable token needs"))
        self.assertEqual(calls, [("both-pat", "appFAKE00000000AA")], "one check, not two")
        resp, calls = self._put({"programFilterEnabled": True, "programFilterColumn": "Program",
                                 "pat": "both-pat"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(calls), 1)

    def test_a_resent_blank_or_cleared_token_is_never_checked(self) -> None:
        for body in ({"pat": "fake-pat"}, {"pat": " fake-pat "}, {"pat": ""}, {"sourceUrl": FAKE_URL},
                     {"pat": None}):
            with self.subTest(body=body):
                resp, calls = self._put(body, "403")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()


class TokenCheckPutNoKeyTests(pat_keys.NoKeyMixin, TokenCheckPutTests):
    """TokenCheckPutTests with no key and the flag on: tokens stored in clear."""
