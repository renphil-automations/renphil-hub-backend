"""FI-5: the cache refresh hook, one schema read per base, and the two field
ID scripts (plan_airtable_field_ids_2026-11-26.md §4.6, §7;
design_airtable_field_ids_fi5_refresh_hook_2026-12-01.md §3 to §5, §7).

Airtable is never called: `FakeBase` stands in for pyairtable's `Api` with
one base of several tables, counts schema calls per base, renames, deletes
and refuses. The database is the in-memory SQLite fixture of the router
tests. The cache is `FakeCacheService` (no TTL: a test "expires" a key by
deleting it).

* `AlsoCacheTests`: `also_cache` / `also_lists` on the live schema read.
* `AgeCheckTests`: `field_list_needs_refresh`.
* `HookTests`: the hook in POST /data/airtable/cache/refresh, end to end.
* `ConvertScriptTests` / `ReverseScriptTests`: the scripts.
"""

from __future__ import annotations

import io
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest import mock

from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.helpers import airtable_field_ids as fi
from app.services.airtable_service import AirtableService
from app.services.gridstack_service import (
    AIRTABLE_CHART_WIDGET_TYPE,
    AIRTABLE_METRIC_WIDGET_TYPE,
    AIRTABLE_WIDGET_TYPE,
    airtable_tables_in_use,
)
from tests.test_airtable_field_id_reads import (
    F_AMOUNT,
    F_EMAIL,
    F_NAME,
    F_STATUS,
    _error,
    _settings,
)
from tests.test_airtable_personalize import _AirtableAccessControlFixture
from tests.test_airtable_widget_cache import FakeCacheService


def _tbl(n: int) -> str:
    return "tbl" + f"FIVETABLE{n}".ljust(14, "0")


BASE = "appFIVEBASE000001"  # app + 14
OTHER_BASE = "appFIVEBASE000002"
T1, T2, T3, T4 = _tbl(1), _tbl(2), _tbl(3), _tbl(4)
F_OTHER = "fldOTHERTABLE0001"


def url(table: str, base: str = BASE) -> str:
    return f"https://airtable.com/{base}/{table}/viwFIVEVIEW000001"


def key(cache: FakeCacheService, table: str, base: str = BASE) -> str:
    return cache.build_key("widget_field_list", {"base_id": base, "table_id": table})


def marker_key(cache: FakeCacheService, table: str, base: str = BASE) -> str:
    return key(cache, table, base) + AirtableService._SCHEMA_NEGATIVE_CACHE_SUFFIX


class FakeBase:
    """pyairtable's `Api`, schema side only: `api.base(id).schema()` is ONE
    call returning every table of the base (like Airtable's)."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, list[list[str]]]] = {
            BASE: {
                T1: [[F_NAME, "Name"], [F_EMAIL, "Email"], [F_AMOUNT, "Amount"], [F_STATUS, "Status"]],
                T2: [[F_NAME, "Name"], [F_AMOUNT, "Amount"]],
                T3: [[F_OTHER, "Other"]],
                T4: [[F_OTHER, "Unused"]],
            },
            OTHER_BASE: {T1: [[F_NAME, "Name"]]},
        }
        self.schema_calls: dict[str, int] = {}
        self.denied_tokens: set[str] = set()
        self.fail_base = False

    @property
    def total_calls(self) -> int:
        return sum(self.schema_calls.values())

    def rename(self, table: str, field_id: str, name: str, base: str = BASE) -> None:
        for entry in self.tables[base][table]:
            if entry[0] == field_id:
                entry[1] = name

    def api_class(self):
        fake = self

        class _BaseSchema:
            def __init__(self, base_id: str) -> None:
                self.tables = [
                    SimpleNamespace(
                        id=tid,
                        name=f"Table {tid}",
                        fields=[
                            SimpleNamespace(id=fid, name=name, type="singleLineText", options=None)
                            for fid, name in fields
                        ],
                    )
                    for tid, fields in fake.tables.get(base_id, {}).items()
                ]

            def table(self, id_or_name: str):
                for t in self.tables:
                    if t.id == id_or_name or t.name == id_or_name:
                        return t
                raise KeyError(id_or_name)

        class _Base:
            def __init__(self, api_key: str, base_id: str) -> None:
                self.api_key, self.base_id = api_key, base_id

            def schema(self):
                fake.schema_calls[self.base_id] = fake.schema_calls.get(self.base_id, 0) + 1
                if self.api_key in fake.denied_tokens:
                    raise _error(403, "INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND", "denied")
                if fake.fail_base:
                    raise _error(503, "SERVICE_UNAVAILABLE", "down")
                return _BaseSchema(self.base_id)

        class _Api:
            def __init__(self, api_key: str, *, retry_strategy: object = None) -> None:
                self.api_key = api_key

            def base(self, base_id: str):
                return _Base(self.api_key, base_id)

        return _Api


class _ServiceBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.airtable = FakeBase()
        self.cache = FakeCacheService(enabled=True)
        for patcher in (
            mock.patch("app.services.airtable_service.Api", self.airtable.api_class()),
            mock.patch("app.services.airtable_service.get_cache_service", return_value=self.cache),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = AirtableService(_settings())


# ══ also_cache (design §3.2.1) ═════════════════════════════════════════


class AlsoCacheTests(_ServiceBase):
    async def test_without_also_cache_only_the_requested_table_is_written_as_before(self) -> None:
        before = datetime.now(timezone.utc)
        field_list, status = await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="pat"
        )
        self.assertEqual(status, "ok")
        self.assertEqual(self.airtable.schema_calls, {BASE: 1})
        self.assertEqual(
            sorted(k for k in self.cache.store if "widget_field_list" in k), [key(self.cache, T1)]
        )
        entry = self.cache.store[key(self.cache, T1)]
        # Exactly the pre-FI-5 entry: same keys, same field list, same TTL.
        self.assertEqual(set(entry), {"field_list_v", "hints", "fields", "read_at"})
        self.assertEqual(entry["fields"], field_list.to_cache())
        self.assertGreaterEqual(datetime.fromisoformat(entry["read_at"]), before)
        self.assertEqual(self.cache.ttl_by_key[key(self.cache, T1)], 21_600)

    async def test_also_cache_writes_the_given_tables_only_with_one_read_at(self) -> None:
        lists: dict[str, Any] = {}
        _list, status = await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="pat", also_cache=[T2, T1], also_lists=lists
        )
        self.assertEqual(status, "ok")
        self.assertEqual(self.airtable.schema_calls, {BASE: 1}, "one read for the base")
        e1, e2 = self.cache.store[key(self.cache, T1)], self.cache.store[key(self.cache, T2)]
        self.assertEqual(e1["read_at"], e2["read_at"])
        self.assertEqual([f["id"] for f in e2["fields"]], [F_NAME, F_AMOUNT])
        self.assertEqual(self.cache.ttl_by_key[key(self.cache, T2)], 21_600)
        self.assertNotIn(key(self.cache, T3), self.cache.store, "not asked for")
        self.assertNotIn(key(self.cache, T4), self.cache.store)
        self.assertEqual(sorted(lists), [T2])
        self.assertEqual(lists[T2].name_of(F_AMOUNT), "Amount")

    async def test_a_sibling_failure_marker_is_left_and_its_fresh_entry_is_served(self) -> None:
        marker = {"reason": "fetch_failed", "status": "failed", "token": None, "checked_at": "x"}
        self.cache.store[marker_key(self.cache, T2)] = dict(marker)
        await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="pat", also_cache=[T2]
        )
        self.assertEqual(self.cache.store[marker_key(self.cache, T2)], marker, "marker untouched")
        calls = self.airtable.total_calls
        field_list, status = await self.service.get_field_list(base_id=BASE, table_id=T2, api_key="pat")
        self.assertEqual((status, self.airtable.total_calls), ("ok", calls))
        self.assertTrue(field_list.has_id(F_AMOUNT))

    async def test_requested_table_missing_fails_as_before_and_siblings_are_written(self) -> None:
        missing = _tbl(9)
        field_list, status = await self.service.refresh_field_list(
            base_id=BASE, table_id=missing, api_key="pat", also_cache=[T2]
        )
        self.assertEqual((field_list, status), (None, "failed"))
        self.assertIn(key(self.cache, T2), self.cache.store)
        self.assertNotIn(key(self.cache, missing), self.cache.store)
        self.assertEqual(self.cache.store[marker_key(self.cache, missing)]["status"], "failed")

    async def test_an_also_cache_table_missing_from_the_response_is_skipped(self) -> None:
        missing = _tbl(9)
        field_list, status = await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="pat", also_cache=[missing, T2]
        )
        self.assertEqual(status, "ok")
        self.assertNotIn(key(self.cache, missing), self.cache.store)
        self.assertNotIn(marker_key(self.cache, missing), self.cache.store)
        self.assertIn(key(self.cache, T2), self.cache.store)

    async def test_a_failed_base_read_writes_no_sibling(self) -> None:
        for setup in ("denied", "down"):
            with self.subTest(setup=setup):
                self.cache.store.clear()
                if setup == "denied":
                    self.airtable.denied_tokens.add("pat")
                else:
                    self.airtable.denied_tokens.clear()
                    self.airtable.fail_base = True
                _list, status = await self.service.refresh_field_list(
                    base_id=BASE, table_id=T1, api_key="pat", also_cache=[T2]
                )
                self.assertEqual(status, "no_permission" if setup == "denied" else "failed")
                self.assertNotIn(key(self.cache, T2), self.cache.store)
                self.assertNotIn(marker_key(self.cache, T2), self.cache.store)
                self.assertIn(marker_key(self.cache, T1), self.cache.store, "as before")


# ══ the age check (design §3.2) ═══════════════════════════════════════


class AgeCheckTests(_ServiceBase):
    def _entry(self, table: str, read_at: Any) -> None:
        entry = {"field_list_v": 1, "hints": {}, "fields": [{"id": F_NAME, "name": "Name"}]}
        if read_at is not None:
            entry["read_at"] = read_at
        self.cache.store[key(self.cache, table)] = entry

    async def _needs(self, max_age: float = 3600) -> bool:
        return await self.service.field_list_needs_refresh(
            base_id=BASE, table_id=T1, api_key="pat", max_age_seconds=max_age
        )

    async def test_young_and_old(self) -> None:
        now = datetime.now(timezone.utc)
        self._entry(T1, (now - timedelta(minutes=10)).isoformat())
        self.assertFalse(await self._needs())
        self.assertTrue(await self._needs(max_age=0), "0 re-reads every pass")
        self._entry(T1, (now - timedelta(hours=2)).isoformat())
        self.assertTrue(await self._needs())
        self.assertEqual(self.airtable.total_calls, 0, "never calls Airtable")

    async def test_no_read_at_or_no_entry_counts_as_old(self) -> None:
        self._entry(T1, None)
        self.assertTrue(await self._needs())
        self.cache.store[key(self.cache, T1)] = {"Name": "text"}  # a bare hints entry
        self.assertTrue(await self._needs())
        self.cache.store.clear()
        self.assertTrue(await self._needs())

    async def test_a_recent_failure_or_the_cache_off_means_no_read(self) -> None:
        self._entry(T1, (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
        self.cache.store[marker_key(self.cache, T1)] = {"status": "failed", "token": None}
        self.assertFalse(await self._needs())
        self.cache.enabled = False
        self.assertFalse(await self._needs())


# ══ the hook in POST /data/airtable/cache/refresh (design §3) ══════════


def _table(**data: Any) -> dict[str, Any]:
    return {"selectedColumns": ["Name", "Amount"], **data}


class _HookBase(_AirtableAccessControlFixture):
    """The hook's fixture and helpers, no tests (GF-2's tests reuse it)."""

    TOKEN = "refresh-secret"

    def setUp(self) -> None:
        super().setUp()
        self.airtable = FakeBase()
        self.cache = FakeCacheService(enabled=True)
        self.warm = mock.AsyncMock(return_value="fresh")
        self.reindex = mock.AsyncMock(return_value=True)
        self.env = {
            "CACHE_REFRESH_TOKEN": self.TOKEN,
            "AIRTABLE_FIELD_ID_CONVERSION": "false",
            "AIRTABLE_FIELD_ID_SYNC_ON_REFRESH": "true",
            "AIRTABLE_FIELD_LIST_MAX_AGE_SECONDS": "3600",
        }
        for patcher in (
            mock.patch("app.services.airtable_service.Api", self.airtable.api_class()),
            mock.patch("app.services.airtable_service.get_cache_service", return_value=self.cache),
            mock.patch("app.routers.airtable.get_cache_service", return_value=self.cache),
            mock.patch("app.routers.airtable.SessionLocalV2", self._session_factory),
            mock.patch("app.routers.airtable.queue_component_reindex", self.reindex),
            mock.patch.object(AirtableService, "warm_widget_cache", self.warm),
            mock.patch.dict(os.environ, self.env),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- helpers --------------------------------------------------------------

    def widget(self, link: str, *, table: str = T1, widget_type: str = AIRTABLE_WIDGET_TYPE,
               pat: str = "pat", **data: Any) -> ComponentV2:
        return self._seed_widget(
            link, widget_type=widget_type, extra_data={"sourceUrl": url(table), "pat": pat, **data}
        )

    def legacy_widget(self, link: str, *, table: str) -> ComponentV2:
        component = ComponentV2(
            link=link, title=link, type=AIRTABLE_METRIC_WIDGET_TYPE,
            gridstack_id=self.root_gridstack.id,
            props={"sourceUrl": url(table), "pat": "pat", "aggregation": "count"},
        )
        self.db.add(component)
        self.db.commit()
        return component

    def content(self, link: str) -> dict[str, Any]:
        db = self._session_factory()
        try:
            component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
            row = db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
            return row.content
        finally:
            db.close()

    def cache_list(self, table: str, *, age: timedelta = timedelta(0)) -> None:
        fields = [{"id": fid, "name": name} for fid, name in self.airtable.tables[BASE][table]]
        self.cache.store[key(self.cache, table)] = {
            "field_list_v": 1, "hints": {}, "fields": fields,
            "read_at": (datetime.now(timezone.utc) - age).isoformat(),
        }

    def refresh(self, link: str | None = None) -> dict[str, Any]:
        path = "/data/airtable/cache/refresh" + (f"?link={link}" if link else "")
        resp = self.client.post(path, headers={"X-Sync-Token": self.TOKEN})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def next_pass(self) -> None:
        """Five minutes later: the 60 s per-component sync locks expired."""
        self.cache._locks.clear()

    RECORD = {F_NAME: ["Name"], F_AMOUNT: ["Amount"]}


class HookTests(_HookBase):
    # -- tests ----------------------------------------------------------------

    def test_off_by_setting_the_refresh_is_as_before(self) -> None:
        self.widget("off-1")
        before = self.content("off-1")
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_SYNC_ON_REFRESH": "false"}), \
                mock.patch("app.routers.airtable._run_field_id_sync") as routine, \
                mock.patch("app.routers.airtable._resolve_widget_read",
                           wraps=__import__("app.routers.airtable", fromlist=["x"])._resolve_widget_read) as resolve:
            body = self.refresh("off-1")
            sweep = self.refresh()
        self.assertEqual(set(body), {"refreshed", "skipped", "oversized", "failed", "elapsed_seconds"})
        self.assertEqual(set(sweep), set(body))
        routine.assert_not_called()
        self.assertTrue(all(c.kwargs["check_sync"] is False for c in resolve.call_args_list))
        self.assertEqual(self.airtable.total_calls, 0)
        self.assertEqual(self.content("off-1"), before)

    def test_the_cache_off_means_no_hook(self) -> None:
        self.widget("nocache-1")
        self.cache.enabled = False
        body = self.refresh("nocache-1")
        self.assertNotIn("field_ids", body)
        self.assertNotIn(fi.FIELD_NAMES_KEY, self.content("nocache-1"))

    def test_runs_after_every_warm_outcome_and_never_touches_the_counter(self) -> None:
        outcomes = {
            "refreshed": "refreshed", "fresh": "skipped", "locked": "skipped",
            "damped": "skipped", "disabled": "skipped", "oversized": "oversized",
            "walk_failed": "failed", "something-new": "failed",
        }
        for i, (warm, counter) in enumerate(outcomes.items()):
            with self.subTest(warm=warm):
                link = f"every-{i}"
                self.widget(link)
                self.warm.return_value = warm
                body = self.refresh(link)
                self.assertEqual(body[counter], 1)
                self.assertEqual(sum(body[c] for c in ("refreshed", "skipped", "oversized", "failed")), 1)
                self.assertEqual(body["field_ids"], {"renamed": 1}, "the record was filled")
                self.assertIn(fi.FIELD_NAMES_KEY, self.content(link))

    def test_runs_after_a_raising_warm_too(self) -> None:
        self.widget("raise-1")
        self.warm.side_effect = RuntimeError("walk exploded")
        body = self.refresh("raise-1")
        self.assertEqual(body["failed"], 1)
        self.assertEqual(body["field_ids"], {"renamed": 1})

    def test_a_raising_sync_leaves_the_counter_as_it_was(self) -> None:
        self.widget("boom-1")
        with mock.patch("app.routers.airtable.sync_field_ids", side_effect=RuntimeError("db down")):
            body = self.refresh("boom-1")
        self.assertEqual((body["skipped"], body["failed"]), (1, 0))
        self.assertEqual(body["field_ids"], {"failed": 1})

    def test_a_raising_age_check_leaves_the_counter_as_it_was(self) -> None:
        self.widget("boom-2", fieldNames=self.RECORD)
        with mock.patch.object(AirtableService, "field_list_needs_refresh", side_effect=RuntimeError("x")):
            body = self.refresh("boom-2")
        self.assertEqual((body["skipped"], body["failed"]), (1, 0))

    def test_flag_off_fills_field_names_and_converts_nothing(self) -> None:
        self.widget("flag-off", selectedColumns=["Name", "Amount"])
        body = self.refresh("flag-off")
        self.assertEqual(body["field_ids"], {"renamed": 1})
        stored = self.content("flag-off")
        self.assertEqual(stored["selectedColumns"], ["Name", "Amount"], "still names")
        self.assertEqual(stored[fi.FIELD_NAMES_KEY], {F_NAME: ["Name"], F_AMOUNT: ["Amount"]})
        self.reindex.assert_not_awaited()

    def test_flag_on_converts_an_unopened_widget(self) -> None:
        self.widget("flag-on", selectedColumns=["Name", "Amount"])
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true"}):
            body = self.refresh("flag-on")
        self.assertEqual(body["field_ids"], {"converted": 1})
        self.assertEqual(self.content("flag-on")["selectedColumns"], [F_NAME, F_AMOUNT])
        self.reindex.assert_not_awaited()

    def test_a_rename_gives_renamed_one_reindex_then_nothing(self) -> None:
        component = self.widget("rename-1", selectedColumns=[F_NAME, F_AMOUNT], fieldNames=self.RECORD)
        self.cache_list(T1, age=timedelta(hours=2))  # past the age limit
        self.airtable.rename(T1, F_AMOUNT, "Grant Amount")
        body = self.refresh("rename-1")
        self.assertEqual(body["field_ids"], {"renamed": 1})
        self.assertEqual(self.content("rename-1")[fi.FIELD_NAMES_KEY][F_AMOUNT], ["Grant Amount", "Amount"])
        self.assertEqual(self.content("rename-1")["selectedColumns"], [F_NAME, F_AMOUNT])
        self.reindex.assert_awaited_once_with([component.id])
        self.assertEqual(self.airtable.total_calls, 1)
        self.next_pass()
        body = self.refresh("rename-1")
        self.assertEqual(body["field_ids"], {"unchanged": 1})
        self.assertEqual(self.reindex.await_count, 1)
        self.assertEqual(self.airtable.total_calls, 1, "a young list: no call")

    def test_a_young_list_hides_a_rename_until_the_age_limit(self) -> None:
        self.widget("young-1", selectedColumns=[F_NAME, F_AMOUNT], fieldNames=self.RECORD)
        self.cache_list(T1, age=timedelta(minutes=10))
        self.airtable.rename(T1, F_AMOUNT, "Grant Amount")
        self.assertEqual(self.refresh("young-1")["field_ids"], {"unchanged": 1})
        self.assertEqual(self.airtable.total_calls, 0)
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_LIST_MAX_AGE_SECONDS": "0"}):
            self.next_pass()
            self.assertEqual(self.refresh("young-1")["field_ids"], {"renamed": 1})

    def test_an_entry_without_read_at_is_re_read_once(self) -> None:
        self.widget("no-read-at", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache.store[key(self.cache, T1)] = {"field_list_v": 1, "hints": {}, "fields": [
            {"id": F_NAME, "name": "Name"}]}
        self.refresh("no-read-at")
        self.assertEqual(self.airtable.total_calls, 1)
        self.assertIn("read_at", self.cache.store[key(self.cache, T1)])
        self.next_pass()
        self.refresh("no-read-at")
        self.assertEqual(self.airtable.total_calls, 1)

    def test_an_edit_lock_gives_locked_and_a_later_pass_writes(self) -> None:
        from app.services.edit_lock_service import acquire, release

        component = self.widget("edit-1")
        acquire(self.db, ("component", component.id), "editor@example.com")
        self.db.commit()
        body = self.refresh("edit-1")
        self.assertEqual(body["field_ids"], {"locked": 1})
        self.assertNotIn(fi.FIELD_NAMES_KEY, self.content("edit-1"))
        self.assertEqual(self.airtable.total_calls, 0, "no Airtable call under the lock")
        release(self.db, ("component", component.id), "editor@example.com")
        self.db.commit()
        self.next_pass()
        self.assertEqual(self.refresh("edit-1")["field_ids"], {"renamed": 1})

    def test_the_per_component_lock_held_gives_locked(self) -> None:
        component = self.widget("lock-1")
        self.cache._locks[f"airtable:v1:field_id_sync:{component.id}"] = "a background read"
        body = self.refresh("lock-1")
        self.assertEqual(body["field_ids"], {"locked": 1})
        self.assertNotIn(fi.FIELD_NAMES_KEY, self.content("lock-1"))

    def test_a_refused_token_without_a_record_costs_one_call_per_hour(self) -> None:
        self.widget("refused-1", pat="no-scope")
        self.airtable.denied_tokens.add("no-scope")
        self.assertEqual(self.refresh("refused-1")["field_ids"], {"no_permission": 1})
        self.assertEqual(self.airtable.total_calls, 1)
        for _ in range(3):
            self.next_pass()
            # The schema markers (60 s) expire; the hour-long marker stays.
            for k in [k for k in self.cache.store if "widget_field_list" in k]:
                del self.cache.store[k]
            self.assertEqual(self.refresh("refused-1")["field_ids"], {"no_permission": 1})
        self.assertEqual(self.airtable.total_calls, 1)
        # An hour later: one more call.
        for k in [k for k in self.cache.store if "field_id_sync_refused" in k]:
            del self.cache.store[k]
        self.next_pass()
        self.refresh("refused-1")
        self.assertEqual(self.airtable.total_calls, 2)

    def test_unchanged_widgets_with_young_lists_cost_no_call_and_no_session(self) -> None:
        for i in range(3):
            self.widget(f"calm-{i}", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache_list(T1)
        opened = mock.Mock(wraps=self._session_factory)
        with mock.patch("app.routers.airtable.SessionLocalV2", opened):
            body = self.refresh()
        self.assertEqual(body["field_ids"], {"unchanged": 3})
        self.assertEqual(self.airtable.total_calls, 0)
        opened.assert_not_called()
        self.assertEqual(self.cache._locks, {}, "no sync lock taken")

    def test_one_schema_read_per_base_for_the_used_tables(self) -> None:
        self.widget("base-a", table=T1, selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.widget("base-b", table=T2, widget_type=AIRTABLE_CHART_WIDGET_TYPE,
                    groupField=F_AMOUNT, fieldNames={F_AMOUNT: ["Amount"]})
        self.legacy_widget("base-legacy", table=T3)
        self.cache_list(T1, age=timedelta(hours=2))
        self.cache_list(T2, age=timedelta(hours=2))
        body = self.refresh()
        self.assertEqual(self.airtable.schema_calls, {BASE: 1}, "one read for both tables")
        for table in (T1, T2, T3):
            age = datetime.now(timezone.utc) - datetime.fromisoformat(
                self.cache.store[key(self.cache, table)]["read_at"]
            )
            self.assertLess(age, timedelta(minutes=1), table)
        self.assertNotIn(key(self.cache, T4), self.cache.store, "no widget uses T4")
        # The legacy widget: its sync fails (`props`), never the cache counter.
        self.assertEqual(body["failed"], 0)
        self.assertEqual(body["field_ids"].get("failed"), 1)

    def test_a_widget_without_a_record_is_not_read_twice(self) -> None:
        self.widget("fresh-1")
        self.cache_list(T1, age=timedelta(hours=2))
        self.refresh("fresh-1")
        self.assertEqual(self.airtable.total_calls, 1, "the sync's own live read only")

    def test_a_recent_failure_means_no_age_read(self) -> None:
        self.widget("failing-1", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache_list(T1, age=timedelta(hours=2))
        self.cache.store[marker_key(self.cache, T1)] = {"status": "failed", "token": None}
        self.refresh("failing-1")
        self.assertEqual(self.airtable.total_calls, 0)

    def test_field_ids_in_the_sweep_and_single_forms(self) -> None:
        self.widget("sum-a")
        self.widget("sum-b", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache_list(T1)
        body = self.refresh()
        self.assertEqual(body["field_ids"], {"renamed": 1, "unchanged": 1})
        self.assertEqual(body["skipped"], 2)
        self.next_pass()
        self.assertEqual(self.refresh("sum-a")["field_ids"], {"unchanged": 1})

    def test_the_hook_never_touches_another_component(self) -> None:
        self.widget("mine")
        self.widget("theirs")
        theirs = self.content("theirs")
        self.refresh("mine")
        self.assertEqual(self.content("theirs"), theirs)


class UsedTablesTests(_AirtableAccessControlFixture):
    def test_tables_of_the_base_from_every_airtable_widget_legacy_included(self) -> None:
        self._seed_widget("u-1", extra_data={"sourceUrl": url(T1)})
        self._seed_widget("u-2", widget_type=AIRTABLE_METRIC_WIDGET_TYPE, extra_data={"sourceUrl": url(T2)})
        self._seed_widget("u-3", extra_data={"sourceUrl": url(T1, OTHER_BASE)})
        self._seed_widget("u-4", widget_type="banner", extra_data={"sourceUrl": url(T4)})
        self.db.add(ComponentV2(link="u-5", title="l", type=AIRTABLE_CHART_WIDGET_TYPE,
                                gridstack_id=self.root_gridstack.id, props={"sourceUrl": url(T3)}))
        self.db.commit()
        self.assertEqual(airtable_tables_in_use(self.db, BASE), {T1, T2, T3})


# ══ the scripts (design §4, §5) ═════════════════════════════════════════


class _ScriptBase(_AirtableAccessControlFixture):
    def setUp(self) -> None:
        super().setUp()
        self.airtable = FakeBase()
        self.cache = FakeCacheService(enabled=False)  # a local run: often no cache
        for patcher in (
            mock.patch("app.services.airtable_service.Api", self.airtable.api_class()),
            mock.patch("app.services.airtable_service.get_cache_service", return_value=self.cache),
            mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "false"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = AirtableService(_settings())

    def widget(self, link: str, *, table: str = T1, pat: str = "pat", **data: Any) -> ComponentV2:
        return self._seed_widget(link, extra_data={"sourceUrl": url(table), "pat": pat, **data})

    def content(self, link: str) -> dict[str, Any]:
        db = self._session_factory()
        try:
            component = db.query(ComponentV2).filter(ComponentV2.link == link).first()
            return db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first().content
        finally:
            db.close()

    def all_contents(self) -> list[Any]:
        db = self._session_factory()
        try:
            return [r.content for r in db.query(PageContentV2).order_by(PageContentV2.id).all()]
        finally:
            db.close()


class ConvertScriptTests(_ScriptBase):
    def _run(self, *, apply: bool = False, link: str | None = None, flag: bool = False):
        import asyncio

        from scripts import airtable_field_ids_convert as script

        out = io.StringIO()
        self.sleep = mock.AsyncMock()
        self.reindex = mock.AsyncMock()
        db = self._session_factory()
        try:
            with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true" if flag else "false"}):
                code = asyncio.run(script.run(db, self.service, apply=apply, link=link, out=out,
                                              sleep=self.sleep, reindex=self.reindex))
        finally:
            db.close()
        return code, out.getvalue()

    def _seed_mixed(self) -> None:
        self.widget("c-names", selectedColumns=["Name", "Amount"])
        self.widget("c-missing", table=T2, selectedColumns=["Name", "Gone"])
        self.widget("c-denied", pat="no-scope", selectedColumns=["Name"])
        self.airtable.denied_tokens.add("no-scope")

    def test_the_dry_run_reports_and_writes_nothing_flag_on_or_off(self) -> None:
        self._seed_mixed()
        before = self.all_contents()
        for flag in (False, True):
            with self.subTest(flag=flag):
                code, out = self._run(flag=flag)
                self.assertEqual(self.all_contents(), before)
                self.assertEqual(code, 0)
                self.assertIn("[converted] link=c-names", out)
                self.assertIn(f"setting selectedColumns: 'Amount' -> {F_AMOUNT} (current name 'Amount')", out)
                self.assertIn("[converted] link=c-missing", out)
                self.assertIn("missing: 'Gone' (column)", out)
                self.assertIn("[no_permission] link=c-denied", out)
                self.assertIn("Dry run: nothing was written (database or cache).", out)
                self.assertNotIn("no-scope", out, "never a token")
        self.reindex.assert_not_awaited()

    def test_one_schema_read_per_base_and_token_with_a_pause_between(self) -> None:
        self._seed_mixed()
        self._run()
        # base x {pat, no-scope}: two reads, T1 and T2 of `pat` from one.
        self.assertEqual(self.airtable.schema_calls, {BASE: 2})
        self.sleep.assert_awaited_once()

    def test_apply_converts_and_a_second_run_reports_unchanged(self) -> None:
        self.widget("a-1", selectedColumns=["Name", "Amount"])
        code, out = self._run(apply=True, flag=True)
        self.assertEqual(code, 0)
        self.assertIn("[converted] link=a-1", out)
        stored = self.content("a-1")
        self.assertEqual(stored["selectedColumns"], [F_NAME, F_AMOUNT])
        self.assertEqual(stored[fi.FIELD_NAMES_KEY], {F_NAME: ["Name"], F_AMOUNT: ["Amount"]})
        self.reindex.assert_not_awaited()
        code, out = self._run(apply=True, flag=True)
        self.assertIn("[unchanged] link=a-1", out)

    def test_link_limits_it_to_one_widget(self) -> None:
        self.widget("one-a", selectedColumns=["Name"])
        self.widget("one-b", selectedColumns=["Name"])
        code, out = self._run(apply=True, link="one-a", flag=True)
        self.assertIn("link=one-a", out)
        self.assertNotIn("link=one-b", out)
        self.assertNotIn(fi.FIELD_NAMES_KEY, self.content("one-b"))
        code, out = self._run(link="nope")
        self.assertEqual(code, 1)

    def test_locked_and_legacy_widgets_are_reported(self) -> None:
        from app.services.edit_lock_service import acquire

        locked = self.widget("l-locked", selectedColumns=["Name"])
        acquire(self.db, ("component", locked.id), "editor@example.com")
        self.db.commit()
        self.db.add(ComponentV2(link="l-legacy", title="l", type=AIRTABLE_WIDGET_TYPE,
                                gridstack_id=self.root_gridstack.id,
                                props={"sourceUrl": url(T1), "pat": "pat", "selectedColumns": ["Name"]}))
        self.db.commit()
        code, out = self._run()
        self.assertIn("[locked] link=l-locked", out)
        self.assertIn("[failed] link=l-legacy", out)
        self.assertIn("legacy widget: its data is still in props", out)
        self.assertIn("legacy widgets (data in props, counted as failed): 1", out)
        self.assertEqual(code, 1, "a failed widget")
        self.assertEqual(self.airtable.total_calls, 0, "neither needs a read")

    def test_main_prints_host_and_flag_first_and_apply_refuses_with_the_flag_off(self) -> None:
        from scripts import airtable_field_ids_convert as script

        out = io.StringIO()
        with mock.patch.object(script, "database_host", return_value="ep-test-host"), \
                mock.patch.object(script, "run") as run:
            code = script.main(["--apply"], out=out)
        self.assertEqual(code, 2)
        run.assert_not_called()
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[1:4], [
            "Database host: ep-test-host",
            "Flag in THIS environment file (AIRTABLE_FIELD_ID_CONVERSION): off",
            "Flag you say the deployed backend has (--server-flag): not given",
        ])
        self.assertIn("is off. Turn it on first", out.getvalue())

    def test_main_runs_the_dry_run_after_the_header_without_the_connection_string(self) -> None:
        from scripts import airtable_field_ids_convert as script

        self.widget("m-1", selectedColumns=["Name"])
        out = io.StringIO()
        with mock.patch.object(script, "database_host", return_value="ep-test-host"), \
                mock.patch("app.db_v2.database.SessionLocalV2", self._session_factory), \
                mock.patch("app.dependencies.get_airtable_service", return_value=self.service), \
                mock.patch("asyncio.sleep", mock.AsyncMock()):
            code = script.main([], out=out)
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertLess(text.index("Database host"), text.index("[converted] link=m-1"))
        for secret in ("postgresql", "://", "pat'", os.environ.get("DATABASE_URL_V2") or "\x00"):
            self.assertNotIn(secret, text)


class ReverseScriptTests(_ScriptBase):
    def _run(self, *, apply: bool = False, link: str | None = None, allow_stored_names: bool = False):
        import asyncio

        from scripts import airtable_field_ids_to_names as script

        out = io.StringIO()
        self.sleep = mock.AsyncMock()
        db = self._session_factory()
        try:
            code = asyncio.run(script.run(db, self.service, apply=apply, link=link, out=out,
                                          allow_stored_names=allow_stored_names, sleep=self.sleep))
        finally:
            db.close()
        return code, out.getvalue()

    def test_every_saved_id_back_to_its_current_name_names_untouched(self) -> None:
        # GF-2 G2.1: the names come from the live list (renamed in Airtable).
        self.airtable.rename(T1, F_NAME, "Full Name")
        self.widget(
            "r-1",
            selectedColumns=[F_NAME, "Amount"],
            filters=[{"field": F_STATUS, "operator": "eq", "value": "Open"}],
            personalizeColumn=F_EMAIL,
            fieldNames={F_NAME: ["Full Name", "Name"], F_STATUS: ["Status"], F_EMAIL: ["Email"]},
        )
        before = self.content("r-1")
        code, out = self._run()
        self.assertEqual((code, self.content("r-1")), (0, before), "dry run writes nothing")
        self.assertIn(f"{F_NAME} -> 'Full Name'", out)
        code, out = self._run(apply=True)
        self.assertEqual(code, 0)
        stored = self.content("r-1")
        self.assertEqual(stored["selectedColumns"], ["Full Name", "Amount"])
        self.assertEqual(stored["filters"][0]["field"], "Status")
        self.assertEqual(stored["personalizeColumn"], "Email")
        self.assertEqual(stored[fi.FIELD_NAMES_KEY], before[fi.FIELD_NAMES_KEY], "kept")
        self.assertEqual(stored["pat"], "pat")
        code, out = self._run(apply=True)
        self.assertIn("[unchanged] link=r-1", out)
        self.assertEqual(self.content("r-1"), stored, "twice changes nothing")

    def test_an_unknown_id_is_left_and_reported(self) -> None:
        # GF-2: `unknown` only arises from the stored names (no live list).
        self.widget("r-unknown", pat="no-scope", selectedColumns=[F_NAME, F_AMOUNT],
                    fieldNames={F_NAME: ["Name"]})
        self.airtable.denied_tokens.add("no-scope")
        code, out = self._run(apply=True, allow_stored_names=True)
        self.assertEqual(code, 1)
        self.assertIn("[unknown] link=r-unknown", out)
        self.assertIn(f"unknown: {F_AMOUNT} is not in fieldNames", out)
        self.assertEqual(self.content("r-unknown")["selectedColumns"], ["Name", F_AMOUNT])

    def test_a_locked_widget_is_not_written(self) -> None:
        from app.services.edit_lock_service import acquire

        component = self.widget("r-locked", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        acquire(self.db, ("component", component.id), "editor@example.com")
        self.db.commit()
        code, out = self._run(apply=True)
        self.assertIn("[locked] link=r-locked", out)
        self.assertEqual(self.content("r-locked")["selectedColumns"], [F_NAME])

    def test_main_refuses_apply_with_the_flag_on_and_warns_on_a_dry_run(self) -> None:
        from scripts import airtable_field_ids_to_names as script

        self.widget("r-main", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true"}), \
                mock.patch.object(script, "database_host", return_value="ep-test-host"), \
                mock.patch("app.db_v2.database.SessionLocalV2", self._session_factory), \
                mock.patch("app.dependencies.get_airtable_service", return_value=self.service):
            out = io.StringIO()
            self.assertEqual(script.main(["--apply", "--server-flag", "on"], out=out), 2)
            self.assertIn("AIRTABLE_FIELD_ID_CONVERSION is on. Turn it off first.", out.getvalue())
            self.assertEqual(self.content("r-main")["selectedColumns"], [F_NAME])
            out = io.StringIO()
            self.assertEqual(script.main([], out=out), 0)
            text = out.getvalue()
        self.assertEqual(text.splitlines()[1:3], [
            "Database host: ep-test-host",
            "Flag in THIS environment file (AIRTABLE_FIELD_ID_CONVERSION): on",
        ])
        self.assertIn("Warning:", text)
        self.assertIn("[reverted] link=r-main", text)
        self.assertEqual(self.content("r-main")["selectedColumns"], [F_NAME], "dry run")


class DatabaseHostTests(unittest.TestCase):
    def test_the_host_label_only(self) -> None:
        from app.db_v2.database import engine_v2
        from scripts.airtable_field_ids_common import database_host

        host = database_host()
        self.assertEqual(host, (engine_v2.url.host or "").split(".")[0] or "(no host)")
        for part in ("://", "@", engine_v2.url.password or "\x00", engine_v2.url.username or "\x00"):
            self.assertNotIn(part, host)


class IdsToNamesTests(unittest.TestCase):
    def test_pure(self) -> None:
        settings = {"groupField": F_STATUS, "sumField": "Amount", "drilldownFields": [F_NAME, F_OTHER]}
        out, reverted, unknown = fi.ids_to_names(settings, {F_STATUS: ["Stage", "Status"], F_NAME: ["Name"]})
        self.assertEqual(out, {"groupField": "Stage", "sumField": "Amount", "drilldownFields": ["Name", F_OTHER]})
        self.assertEqual(reverted, {F_STATUS: "Stage", F_NAME: "Name"})
        self.assertEqual(unknown, [F_OTHER])
        self.assertEqual(settings["groupField"], F_STATUS, "input untouched")


if __name__ == "__main__":
    unittest.main()
