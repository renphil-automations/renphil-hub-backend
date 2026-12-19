"""GF-2 (plan_airtable_field_ids_gap_fixes_2026-12-04.md §4): the field ID
scripts' and the cache refresh hook's failure and rollback paths.

Airtable is never called (`FakeBase` from the FI-5 tests); the database is
the in-memory SQLite fixture; the cache is `FakeCacheService` (no TTL: a
test "expires" a key by deleting it).

* `HideParametersTests` (G2.4): no bound value in a database error.
* `ScriptFailureTests` (G2.3): a failing widget never stops a run.
* `ReverseLiveListTests` (G2.1): names checked against the live list.
* `DryRunCacheTests` (G2.7): a dry run writes no cache entry.
* `ServerFlagTests` (G2.2): --apply needs --server-flag.
* `RefusalHoldTests` (G2.5): one schema call per hour for a held widget.
* `HardeningTests` (G2.6) and `MissingTests` (G2.8).
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import unittest
from datetime import timedelta
from typing import Any
from unittest import mock

import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db_v2.models.component import ComponentV2
from app.db_v2.models.page_content import PageContentV2
from app.helpers import airtable_field_ids as fi
from app.services.airtable_service import AirtableService
from app.services.gridstack_service import AIRTABLE_WIDGET_TYPE
from tests import test_airtable_field_ids_fi5 as fi5
from tests.test_airtable_field_id_reads import F_AMOUNT, F_EMAIL, F_NAME, F_STATUS

T1, T2, BASE = fi5.T1, fi5.T2, fi5.BASE
SECRET = "pat-SECRET-0123456789"
F_NEW = "fldNEWEMAILFIELD1"


def _per_token_key(cache: Any, table: str, token: str) -> str:
    cache_key = fi5.key(cache, table)
    return AirtableService._schema_refusal_key(cache_key, AirtableService._token_fingerprint(token))


def _connection_error() -> OperationalError:
    return OperationalError("SELECT 1", {}, ConnectionError("server closed the connection"))


# ══ G2.4: no bound value in a database error ══════════════════════════════


class HideParametersTests(fi5._HookBase):
    def test_a_statement_error_quotes_bound_values_unless_hidden(self) -> None:
        # The confirmation G2.4 started from: without hide_parameters the
        # message carries the value.
        for hide, leaks in ((False, True), (True, False)):
            engine = sa.create_engine("sqlite://", hide_parameters=hide)
            with engine.connect() as conn:
                with self.assertRaises(sa.exc.DBAPIError) as ctx:
                    conn.execute(sa.text("INSERT INTO no_such_table VALUES (:c)"), {"c": SECRET})
            self.assertEqual(SECRET in str(ctx.exception), leaks, hide)
            engine.dispose()

    def test_both_app_engines_hide_parameters(self) -> None:
        from app.database import engine
        from app.db_v2.database import engine_v2

        self.assertTrue(engine.hide_parameters)
        self.assertTrue(engine_v2.hide_parameters)

    def test_the_sync_routine_logs_a_database_error_without_the_token(self) -> None:
        from app.db_v2.database import engine_v2

        self.widget("leak-1", pat=SECRET)
        # A statement binding the whole content (token included), on an
        # engine configured like the app's, failing inside the sync.
        failing = sa.create_engine(
            "sqlite://", hide_parameters=engine_v2.hide_parameters, poolclass=sa.pool.NullPool
        )

        def _boom(db, link, **kwargs):
            with failing.connect() as conn:
                conn.execute(sa.text("UPDATE no_such_table SET content = :c"), {"c": f'{{"pat": "{SECRET}"}}'})

        with mock.patch("app.routers.airtable.sync_field_ids", side_effect=_boom), \
                self.assertLogs("app.routers.airtable", level="ERROR") as logs:
            body = self.refresh("leak-1")
        failing.dispose()
        self.assertEqual(body["field_ids"], {"failed": 1})
        formatter = logging.Formatter()
        text = "\n".join(formatter.format(record) for record in logs.records)
        self.assertIn("OperationalError", text, "the traceback is logged")
        self.assertIn("SQL parameters hidden", text)
        self.assertNotIn(SECRET, text)


# ══ the scripts: shared helpers ═══════════════════════════════════════════


class _Scripts(fi5._ScriptBase):
    def convert(self, *, apply: bool = False, link: str | None = None, flag: bool | None = None):
        from scripts import airtable_field_ids_convert as script

        out = io.StringIO()
        self.reindex = mock.AsyncMock()
        db = self._session_factory()
        flag = apply if flag is None else flag
        try:
            with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true" if flag else "false"}):
                code = asyncio.run(script.run(db, self.service, apply=apply, link=link, out=out,
                                              sleep=mock.AsyncMock(), reindex=self.reindex))
        finally:
            db.close()
        return code, out.getvalue()

    def reverse(self, *, apply: bool = False, link: str | None = None, allow_stored_names: bool = False):
        from scripts import airtable_field_ids_to_names as script

        out = io.StringIO()
        db = self._session_factory()
        try:
            code = asyncio.run(script.run(db, self.service, apply=apply, link=link, out=out,
                                          allow_stored_names=allow_stored_names, sleep=mock.AsyncMock()))
        finally:
            db.close()
        return code, out.getvalue()

    def id_widget(self, link: str, **data: Any) -> ComponentV2:
        """A converted Table: IDs saved, `fieldNames` filled."""
        defaults = {
            "selectedColumns": [F_NAME, F_AMOUNT],
            "fieldNames": {F_NAME: ["Name"], F_AMOUNT: ["Amount"]},
        }
        return self.widget(link, **{**defaults, **data})


# ══ G2.3: --apply (and a dry run) survives a failing widget ════════════════


class ScriptFailureTests(_Scripts):
    def test_convert_apply_goes_on_past_a_failing_widget_and_prints_the_class_only(self) -> None:
        from app.services import airtable_field_id_sync as sync_module
        from scripts import airtable_field_ids_convert as script

        for name in ("f-1", "f-2", "f-3"):
            self.widget(name, selectedColumns=["Name"])
        real = sync_module.sync_field_ids

        def _sync(db, link, **kwargs):
            if link == "f-2":
                raise ValueError(f"row holds {SECRET}")
            return real(db, link, **kwargs)

        with mock.patch.object(script, "sync_field_ids", side_effect=_sync):
            code, out = self.convert(apply=True)
        self.assertEqual(code, 1)
        self.assertIn("[converted] link=f-1", out)
        self.assertIn("[failed] link=f-2", out)
        self.assertIn("error: ValueError while processing this widget", out)
        self.assertIn("[converted] link=f-3", out)
        self.assertIn("Summary:", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn("row holds", out, "never the message")
        self.assertEqual(self.content("f-1")["selectedColumns"], [F_NAME])
        self.assertEqual(self.content("f-2")["selectedColumns"], ["Name"])
        self.assertEqual(self.content("f-3")["selectedColumns"], [F_NAME])

    def test_reverse_apply_goes_on_past_a_failing_widget(self) -> None:
        from app.services.airtable_field_id_sync import _conditional_write
        from scripts import airtable_field_ids_to_names as script

        for name in ("r-1", "r-2", "r-3"):
            self.id_widget(name)
        r2_row = self.db.query(ComponentV2).filter(ComponentV2.link == "r-2").first().page_content_id

        def _write(db, row_id, as_read, new):
            if row_id == r2_row:
                raise ValueError(f"bad row {SECRET}")
            return _conditional_write(db, row_id, as_read, new)

        with mock.patch.object(script, "_conditional_write", side_effect=_write):
            code, out = self.reverse(apply=True)
        self.assertEqual(code, 1)
        self.assertIn("[reverted] link=r-1", out)
        self.assertIn("[failed] link=r-2", out)
        self.assertIn("[reverted] link=r-3", out)
        self.assertIn("Summary:", out)
        self.assertIn("1 widgets still hold IDs", out)
        self.assertNotIn(SECRET, out)
        self.assertEqual(self.content("r-1")["selectedColumns"], ["Name", "Amount"])
        self.assertEqual(self.content("r-2")["selectedColumns"], [F_NAME, F_AMOUNT])
        self.assertEqual(self.content("r-3")["selectedColumns"], ["Name", "Amount"])

    def test_a_dry_run_goes_on_past_a_failing_widget_too(self) -> None:
        from scripts import airtable_field_ids_convert as script

        self.widget("d-1", selectedColumns=["Name"])
        self.widget("d-2", selectedColumns=["Name"])
        calls = {"n": 0}
        real = script.plan_field_id_sync

        def _plan(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeyError(SECRET)
            return real(*args, **kwargs)

        with mock.patch.object(script, "plan_field_id_sync", side_effect=_plan):
            code, out = self.convert()
        self.assertEqual(code, 1)
        self.assertIn("[failed] link=d-1", out)
        self.assertIn("[converted] link=d-2", out)
        self.assertNotIn(SECRET, out)

    def test_three_connection_errors_in_a_row_stop_the_run_with_a_summary(self) -> None:
        from scripts import airtable_field_ids_to_names as script

        for i in range(5):
            self.id_widget(f"c-{i}")
        with mock.patch.object(script, "_conditional_write", side_effect=_connection_error()):
            code, out = self.reverse(apply=True)
        self.assertEqual(code, 1)
        self.assertEqual(out.count("[failed]"), 3)
        self.assertNotIn("link=c-3", out)
        self.assertIn("Stopped early: 3 database connection errors in a row", out)
        self.assertIn("not processed: 2", out)
        self.assertIn("5 widgets still hold IDs", out)
        self.assertNotIn("server closed the connection", out)

    def test_other_errors_never_stop_the_run(self) -> None:
        from scripts import airtable_field_ids_to_names as script

        for i in range(4):
            self.id_widget(f"v-{i}")
        with mock.patch.object(script, "_conditional_write", side_effect=ValueError("x")):
            code, out = self.reverse(apply=True)
        self.assertEqual(out.count("[failed]"), 4)
        self.assertNotIn("Stopped early", out)

    def test_a_connection_error_between_others_resets_the_count(self) -> None:
        from scripts import airtable_field_ids_to_names as script

        for i in range(5):
            self.id_widget(f"m-{i}")
        effects = [_connection_error(), _connection_error(), ValueError("x"),
                   _connection_error(), _connection_error()]
        with mock.patch.object(script, "_conditional_write", side_effect=effects):
            code, out = self.reverse(apply=True)
        self.assertEqual(out.count("[failed]"), 5)
        self.assertNotIn("Stopped early", out)

    def test_main_prints_the_class_only_when_the_run_itself_fails(self) -> None:
        from scripts import airtable_field_ids_convert as script

        out = io.StringIO()
        with mock.patch.object(script, "database_host", return_value="ep-test-host"), \
                mock.patch("app.db_v2.database.SessionLocalV2", self._session_factory), \
                mock.patch("app.dependencies.get_airtable_service", return_value=self.service), \
                mock.patch.object(script, "load_widgets", side_effect=RuntimeError(SECRET)):
            code = script.main([], out=out)
        self.assertEqual(code, 1)
        self.assertIn("Error: RuntimeError; the run stopped", out.getvalue())
        self.assertNotIn(SECRET, out.getvalue())


# ══ G2.1: the reverse script reads the live list ══════════════════════════


class ReverseLiveListTests(_Scripts):
    def test_a_stale_field_names_record_is_corrected_by_the_live_list(self) -> None:
        # 'Email' renamed to 'Work Email', then a new field named 'Email'.
        self.id_widget("s-1", selectedColumns=[F_NAME], personalizeColumn=F_EMAIL,
                       fieldNames={F_NAME: ["Name"], F_EMAIL: ["Email"]})
        self.airtable.rename(T1, F_EMAIL, "Work Email")
        self.airtable.tables[BASE][T1].append([F_NEW, "Email"])
        code, out = self.reverse()
        self.assertEqual(code, 0)
        self.assertIn(f"{F_EMAIL} -> 'Work Email' (fieldNames said 'Email')", out)
        code, out = self.reverse(apply=True)
        self.assertEqual(code, 0)
        self.assertIn("[reverted] link=s-1", out)
        self.assertEqual(self.content("s-1")["personalizeColumn"], "Work Email")
        self.assertIn("0 widgets still hold IDs", out)
        self.assertNotIn("Do not roll back yet", out)

    def test_an_id_the_live_list_lacks_is_deleted_and_never_written_as_a_name(self) -> None:
        self.id_widget("del-1", selectedColumns=[F_NAME, F_STATUS],
                       fieldNames={F_NAME: ["Name"], F_STATUS: ["Status"]})
        self.airtable.tables[BASE][T1] = [e for e in self.airtable.tables[BASE][T1] if e[0] != F_STATUS]
        code, out = self.reverse(apply=True)
        self.assertEqual(code, 1)
        self.assertIn("[deleted] link=del-1", out)
        self.assertIn(f"deleted: {F_STATUS} is not in the live field list (last known name 'Status')", out)
        self.assertEqual(self.content("del-1")["selectedColumns"], ["Name", F_STATUS])
        self.assertIn("1 widgets still hold IDs", out)
        self.assertIn("Do not roll back yet.", out)

    def test_no_live_list_is_unverified_and_nothing_is_written(self) -> None:
        self.id_widget("u-1", pat="no-scope")
        self.airtable.denied_tokens.add("no-scope")
        before = self.content("u-1")
        code, out = self.reverse(apply=True)
        self.assertEqual(code, 1)
        self.assertIn("[unverified] link=u-1", out)
        self.assertIn("cannot read the table schema", out)
        self.assertIn("--allow-stored-names", out)
        self.assertEqual(self.content("u-1"), before)
        self.assertIn("1 widgets still hold IDs", out)
        self.assertNotIn("no-scope", out, "never a token")

    def test_a_failed_read_or_no_token_is_unverified_too(self) -> None:
        self.id_widget("u-2")
        self.airtable.fail_base = True
        code, out = self.reverse()
        self.assertEqual(code, 1)
        self.assertIn("[unverified] link=u-2", out)
        self.assertIn("could not be read (failed)", out)
        self.airtable.fail_base = False
        self.id_widget("u-3", pat="")
        code, out = self.reverse(link="u-3")
        self.assertIn("[unverified] link=u-3", out)
        self.assertIn("no token saved", out)

    def test_allow_stored_names_falls_back_and_says_so(self) -> None:
        self.id_widget("a-1", pat="no-scope", fieldNames={F_NAME: ["Name"], F_AMOUNT: ["Old Amount"]})
        self.airtable.denied_tokens.add("no-scope")
        code, out = self.reverse(apply=True, allow_stored_names=True)
        self.assertEqual(code, 0)
        self.assertIn("[reverted] link=a-1", out)
        self.assertIn("NOT checked (--allow-stored-names)", out)
        self.assertEqual(self.content("a-1")["selectedColumns"], ["Name", "Old Amount"])

    def test_a_name_two_live_fields_share_fails_the_widget(self) -> None:
        self.id_widget("dup-1")
        self.airtable.tables[BASE][T1].append([F_NEW, "Amount"])
        before = self.content("dup-1")
        code, out = self.reverse(apply=True)
        self.assertEqual(code, 1)
        self.assertIn("[failed] link=dup-1", out)
        self.assertIn("two fields of the live list are named 'Amount'", out)
        self.assertEqual(self.content("dup-1"), before)

    def test_one_schema_read_per_base_and_token_none_for_a_widget_without_ids(self) -> None:
        self.id_widget("b-1")
        self.id_widget("b-2", table=T2, selectedColumns=[F_AMOUNT], fieldNames={F_AMOUNT: ["Amount"]})
        self.widget("b-names", selectedColumns=["Name"])
        self.reverse()
        self.assertEqual(self.airtable.schema_calls, {BASE: 1})

    def test_exit_code_is_zero_only_when_no_widget_still_holds_ids(self) -> None:
        self.id_widget("e-1")
        self.assertEqual(self.reverse(apply=True)[0], 0)
        self.assertEqual(self.reverse(apply=True)[0], 0, "second run: unchanged")


# ══ G2.7: a dry run writes nothing to the shared cache ════════════════════


class DryRunCacheTests(_Scripts):
    def setUp(self) -> None:
        super().setUp()
        self.cache.enabled = True

    def _seed(self) -> None:
        self.widget("dc-names", selectedColumns=["Name"])
        self.widget("dc-t2", table=T2, selectedColumns=["Amount"])
        self.widget("dc-denied", pat="no-scope", selectedColumns=["Name"])
        self.id_widget("dc-ids")
        self.id_widget("dc-ids-denied", pat="no-scope")
        self.id_widget("dc-missing", table=fi5._tbl(9))
        self.airtable.denied_tokens.add("no-scope")

    def test_convert_and_reverse_dry_runs_write_no_cache_entry(self) -> None:
        self._seed()
        self.convert()
        self.reverse()
        self.assertGreater(self.airtable.total_calls, 0, "the reads did happen")
        self.assertEqual(self.cache.store, {}, "no list entry and no failure marker")

    def test_apply_still_writes_the_cache_as_before(self) -> None:
        self.widget("ac-1", selectedColumns=["Name"])
        self.convert(apply=True)
        self.assertIn(fi5.key(self.cache, T1), self.cache.store)


class ServiceWriteCacheTests(fi5._ServiceBase):
    async def test_write_cache_false_writes_nothing_on_any_outcome(self) -> None:
        lists: dict = {}
        got, status = await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="pat", also_cache=[T2], also_lists=lists, write_cache=False
        )
        self.assertEqual(status, "ok")
        self.assertEqual(got.name_of(F_NAME), "Name")
        self.assertIn(T2, lists, "the sibling list is still handed back")
        self.airtable.denied_tokens.add("no-scope")
        self.assertEqual((await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="no-scope", write_cache=False))[1], "no_permission")
        self.assertEqual((await self.service.refresh_field_list(
            base_id=BASE, table_id=fi5._tbl(9), api_key="pat", write_cache=False))[1], "failed")
        self.airtable.fail_base = True
        self.assertEqual((await self.service.refresh_field_list(
            base_id=BASE, table_id=T1, api_key="pat", write_cache=False))[1], "failed")
        self.assertEqual(self.cache.store, {})


# ══ G2.2: --server-flag ═══════════════════════════════════════════════════


class ServerFlagTests(_Scripts):
    def _main(self, module: str, argv: list[str], *, flag: bool) -> tuple[int, str, mock.Mock]:
        import importlib

        script = importlib.import_module(f"scripts.{module}")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AIRTABLE_FIELD_ID_CONVERSION": "true" if flag else "false"}), \
                mock.patch.object(script, "database_host", return_value="ep-test-host"), \
                mock.patch.object(script, "run", mock.AsyncMock(return_value=0)) as run:
            code = script.main(argv, out=out)
        return code, out.getvalue(), run

    def test_header_prints_both_flags_on_separate_lines(self) -> None:
        code, out, _run = self._main("airtable_field_ids_convert", ["--server-flag", "on"], flag=False)
        lines = out.splitlines()
        self.assertIn("Flag in THIS environment file (AIRTABLE_FIELD_ID_CONVERSION): off", lines)
        self.assertIn("Flag you say the deployed backend has (--server-flag): on", lines)

    def test_apply_refuses_without_or_with_a_different_server_flag(self) -> None:
        cases = [
            ("airtable_field_ids_convert", True, [], "--apply needs --server-flag on|off"),
            ("airtable_field_ids_convert", True, ["--server-flag", "off"], "but this environment file has it on"),
            ("airtable_field_ids_to_names", False, [], "--apply needs --server-flag on|off"),
            ("airtable_field_ids_to_names", False, ["--server-flag", "on"], "but this environment file has it off"),
        ]
        for module, flag, extra, message in cases:
            with self.subTest(module=module, extra=extra):
                code, out, run = self._main(module, ["--apply", *extra], flag=flag)
                self.assertEqual(code, 2)
                self.assertIn(message, out)
                run.assert_not_called()

    def test_apply_runs_when_all_three_agree(self) -> None:
        for module, flag, value in (("airtable_field_ids_convert", True, "on"),
                                    ("airtable_field_ids_to_names", False, "off")):
            with self.subTest(module=module), \
                    mock.patch("app.db_v2.database.SessionLocalV2", self._session_factory), \
                    mock.patch("app.dependencies.get_airtable_service", return_value=self.service):
                code, out, run = self._main(module, ["--apply", "--server-flag", value], flag=flag)
                self.assertEqual(code, 0)
                run.assert_called_once()

    def test_a_dry_run_needs_no_server_flag(self) -> None:
        with mock.patch("app.db_v2.database.SessionLocalV2", self._session_factory), \
                mock.patch("app.dependencies.get_airtable_service", return_value=self.service):
            code, out, run = self._main("airtable_field_ids_to_names", [], flag=False)
        self.assertEqual(code, 0)
        run.assert_called_once()


# ══ G2.5: a refused or vanished table costs one schema call per hour ═════


class RefusalHoldTests(fi5._HookBase):
    def expire_short_markers(self, table: str = T1) -> None:
        """The 60 s markers expire; the per-token key holds what it holds."""
        self.cache.store.pop(fi5.marker_key(self.cache, table), None)
        self.next_pass()

    def held_widget(self, link: str = "held-1", *, table: str = T1, pat: str = "no-scope") -> ComponentV2:
        component = self.widget(link, table=table, pat=pat, selectedColumns=[F_NAME, F_AMOUNT],
                                fieldNames=self.RECORD)
        return component

    def test_a_refused_age_check_with_a_record_costs_one_call_per_hour(self) -> None:
        self.held_widget()
        self.airtable.denied_tokens.add("no-scope")
        self.assertEqual(self.refresh("held-1")["field_ids"], {"no_permission": 1})
        self.assertEqual(self.airtable.total_calls, 1)
        hold = self.cache.store[_per_token_key(self.cache, T1, "no-scope")]
        self.assertTrue(hold.get("hold"))
        with mock.patch("app.routers.airtable.airtable_tables_in_use") as used:
            for _ in range(4):
                self.expire_short_markers()
                body = self.refresh("held-1")
                self.assertEqual(body["field_ids"], {"no_permission": 1}, "not failed")
                self.assertEqual((body["failed"], body["skipped"]), (0, 1))
            used.assert_not_called()
        self.assertEqual(self.airtable.total_calls, 1)
        # An hour later the hold expires: one more call.
        del self.cache.store[_per_token_key(self.cache, T1, "no-scope")]
        self.expire_short_markers()
        self.refresh("held-1")
        self.assertEqual(self.airtable.total_calls, 2)

    def test_an_old_cached_list_still_serves_while_held(self) -> None:
        self.held_widget()
        self.cache_list(T1, age=timedelta(hours=2))
        self.airtable.denied_tokens.add("no-scope")
        self.assertEqual(self.refresh("held-1")["field_ids"], {"unchanged": 1})
        self.expire_short_markers()
        self.refresh("held-1")
        self.assertEqual(self.airtable.total_calls, 1)

    def test_another_token_on_the_same_table_is_not_stopped(self) -> None:
        self.held_widget()
        self.airtable.denied_tokens.add("no-scope")
        self.refresh("held-1")
        self.widget("other-1", pat="pat", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        # An old list in the cache: only the AGE CHECK can read now.
        self.cache_list(T1, age=timedelta(hours=2))
        self.expire_short_markers()
        self.assertEqual(self.refresh("other-1")["field_ids"], {"unchanged": 1})
        self.assertEqual(self.airtable.total_calls, 2, "the other token's age check read")

    def test_a_new_token_on_the_widget_reads_at_once(self) -> None:
        component = self.held_widget()
        self.airtable.denied_tokens.add("no-scope")
        self.refresh("held-1")
        db = self._session_factory()
        try:
            comp = db.query(ComponentV2).filter(ComponentV2.id == component.id).first()
            row = db.query(PageContentV2).filter(PageContentV2.id == comp.page_content_id).first()
            row.content = {**row.content, "pat": "pat"}
            db.commit()
        finally:
            db.close()
        self.next_pass()
        self.assertEqual(self.refresh("held-1")["field_ids"], {"unchanged": 1})
        self.assertEqual(self.airtable.total_calls, 2)

    def test_a_table_gone_from_the_base_is_held_too(self) -> None:
        gone = fi5._tbl(9)
        self.held_widget("gone-1", table=gone, pat="pat")
        self.assertEqual(self.refresh("gone-1")["field_ids"], {"no_permission": 1})
        self.assertEqual(self.airtable.total_calls, 1)
        for _ in range(3):
            self.expire_short_markers(gone)
            self.assertEqual(self.refresh("gone-1")["field_ids"], {"no_permission": 1})
        self.assertEqual(self.airtable.total_calls, 1, "no base download each pass")

    def test_a_transient_failure_keeps_the_60_second_behaviour(self) -> None:
        self.held_widget("t-1", pat="pat")
        self.airtable.fail_base = True
        self.assertEqual(self.refresh("t-1")["field_ids"], {"failed": 1})
        self.assertNotIn(_per_token_key(self.cache, T1, "pat"), self.cache.store)
        self.expire_short_markers()
        self.refresh("t-1")
        self.assertEqual(self.airtable.total_calls, 2, "read again after the 60 s marker")

    def test_the_per_component_refusal_memory_is_untouched(self) -> None:
        # A widget WITHOUT a record keeps FI-5's per-component marker.
        self.widget("norec-1", pat="no-scope")
        self.airtable.denied_tokens.add("no-scope")
        self.assertEqual(self.refresh("norec-1")["field_ids"], {"no_permission": 1})
        self.assertTrue(any("field_id_sync_refused" in k for k in self.cache.store))
        self.assertFalse(self.cache.store[_per_token_key(self.cache, T1, "no-scope")].get("hold"))


# ══ G2.6: smaller hardening ═══════════════════════════════════════════════


class HardeningTests(fi5._HookBase):
    def test_a_raising_sync_check_falls_back_and_warms_as_before(self) -> None:
        self.widget("plan-1", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache_list(T1)
        with mock.patch("app.services.airtable_field_id_sync.plan_field_id_sync",
                        side_effect=RuntimeError("plan exploded")):
            body = self.refresh("plan-1")
        self.assertEqual((body["skipped"], body["failed"]), (1, 0), "the cache counters as before")
        self.assertEqual(body["field_ids"], {"failed": 1})
        self.warm.assert_awaited_once()
        self.assertIsNotNone(self.warm.await_args.kwargs["id_read"], "warmed by ID, the viewer's key")

    def test_a_failed_used_tables_query_rolls_the_sweep_session_back(self) -> None:
        self.widget("sw-1", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.widget("sw-2", selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache_list(T1, age=timedelta(hours=2))
        from app.routers import airtable as router

        with mock.patch.object(router, "airtable_tables_in_use", side_effect=_connection_error()), \
                mock.patch.object(router, "_rollback_quietly", wraps=router._rollback_quietly) as rollback:
            body = self.refresh()
        rollback.assert_called_once()
        self.assertIsInstance(rollback.call_args.args[0], Session, "the request's session")
        self.assertEqual((body["skipped"], body["failed"]), (2, 0))
        self.assertEqual(self.airtable.total_calls, 1, "the read still ran, without siblings")

    def test_the_endpoint_tail_flag_read_never_fails_the_response(self) -> None:
        self.widget("tail-1")
        from app.routers import airtable as router

        real = router._field_id_hook_on
        calls = {"n": 0}

        def _flaky() -> bool:
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("settings")
            return real()

        with mock.patch.object(router, "_field_id_hook_on", side_effect=_flaky):
            body = self.refresh("tail-1")
        self.assertEqual(body["skipped"], 1)
        self.assertEqual(body["field_ids"], {"renamed": 1}, "the counts collected are kept")

    def test_a_warning_with_the_count_when_field_ids_failed(self) -> None:
        self.widget("w-1")
        self.widget("w-2")
        with mock.patch("app.routers.airtable.sync_field_ids", side_effect=RuntimeError("x")), \
                self.assertLogs("app.routers.airtable", level="WARNING") as logs:
            self.refresh()
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertTrue(any("field_ids failed: 2" in m for m in warnings), warnings)

    def test_no_warning_when_nothing_failed(self) -> None:
        self.widget("ok-1")
        with self.assertLogs("app.routers.airtable", level="INFO") as logs:
            self.refresh("ok-1")
        self.assertFalse([r for r in logs.records if "field_ids failed" in r.getMessage()])


class BlankLinkTests(_Scripts):
    def test_the_convert_dry_run_reports_a_blank_link_as_failed(self) -> None:
        component = self.widget("blank-1", selectedColumns=["Name"])
        self.db.query(ComponentV2).filter(ComponentV2.id == component.id).update({"link": ""})
        self.db.commit()
        code, out = self.convert()
        self.assertEqual(code, 1)
        self.assertIn("[failed] link=- ", out)
        self.assertIn("no link", out)
        self.assertEqual(self.airtable.total_calls, 0)


# ══ G2.8: the tests that were missing ═════════════════════════════════════


class AgeCheckRefusalTests(fi5._ServiceBase):
    async def test_the_per_token_refusal_marker_stops_only_its_token(self) -> None:
        self.airtable.denied_tokens.add("no-scope")
        await self.service.refresh_field_list(base_id=BASE, table_id=T1, api_key="no-scope")
        # The shared copy of a refusal never stops another token.
        for token, needs in (("no-scope", False), ("pat", True)):
            with self.subTest(token=token):
                self.assertEqual(await self.service.field_list_needs_refresh(
                    base_id=BASE, table_id=T1, api_key=token, max_age_seconds=3600), needs)

    async def test_the_hold_is_kept_per_token_with_the_flag(self) -> None:
        self.airtable.denied_tokens.add("no-scope")
        await self.service.refresh_field_list(base_id=BASE, table_id=T1, api_key="no-scope",
                                              hold_seconds=3600)
        self.assertTrue(await self.service.field_list_held(base_id=BASE, table_id=T1, api_key="no-scope"))
        self.assertFalse(await self.service.field_list_held(base_id=BASE, table_id=T1, api_key="pat"))
        self.assertFalse(await self.service.field_list_held(base_id=BASE, table_id=T2, api_key="no-scope"))


class MissingTests(fi5._HookBase):
    def lock_root(self) -> None:
        from app.services.edit_lock_service import acquire

        acquire(self.db, ("tab", self.root_gridstack.parent_tab_id), "editor@example.com")
        self.db.commit()

    def test_two_widgets_of_one_table_cost_one_re_read(self) -> None:
        for name in ("two-a", "two-b"):
            self.widget(name, selectedColumns=[F_NAME], fieldNames={F_NAME: ["Name"]})
        self.cache_list(T1, age=timedelta(hours=2))
        self.refresh()
        self.assertEqual(self.airtable.total_calls, 1)

    def test_an_ancestor_edit_lock_through_the_hook(self) -> None:
        self.widget("anc-1")
        self.lock_root()
        self.assertEqual(self.refresh("anc-1")["field_ids"], {"locked": 1})
        self.assertNotIn(fi.FIELD_NAMES_KEY, self.content("anc-1"))


class MissingScriptTests(_Scripts):
    def lock_root(self) -> None:
        from app.services.edit_lock_service import acquire

        acquire(self.db, ("tab", self.root_gridstack.parent_tab_id), "editor@example.com")
        self.db.commit()

    def test_an_ancestor_edit_lock_through_both_scripts(self) -> None:
        self.widget("al-names", selectedColumns=["Name"])
        self.id_widget("al-ids")
        names, ids = self.content("al-names"), self.content("al-ids")
        self.lock_root()
        for apply in (False, True):
            with self.subTest(apply=apply):
                code, out = self.convert(apply=apply, link="al-names")
                self.assertIn("[locked] link=al-names", out)
                code, out = self.reverse(apply=apply, link="al-ids")
                self.assertIn("[locked] link=al-ids", out)
                self.assertEqual(code, 1)
        self.assertEqual((self.content("al-names"), self.content("al-ids")), (names, ids))
        self.assertEqual(self.airtable.total_calls, 0)

    def test_convert_apply_with_no_permission_removes_the_record(self) -> None:
        self.widget("np-1", pat="no-scope", selectedColumns=["Name"], fieldNames={F_NAME: ["Name"]})
        self.airtable.denied_tokens.add("no-scope")
        code, out = self.convert(apply=True)
        self.assertIn("[no_permission] link=np-1", out)
        self.assertNotIn(fi.FIELD_NAMES_KEY, self.content("np-1"))
        self.assertEqual(self.content("np-1")["selectedColumns"], ["Name"])

    def test_convert_apply_with_a_locked_widget_writes_nothing(self) -> None:
        from app.services.edit_lock_service import acquire

        component = self.widget("lk-1", selectedColumns=["Name"])
        before = self.content("lk-1")
        acquire(self.db, ("component", component.id), "editor@example.com")
        self.db.commit()
        code, out = self.convert(apply=True)
        self.assertIn("[locked] link=lk-1", out)
        self.assertEqual(self.content("lk-1"), before)

    def test_reverse_legacy_branch(self) -> None:
        self.db.add(ComponentV2(link="lg-ids", title="l", type=AIRTABLE_WIDGET_TYPE,
                                gridstack_id=self.root_gridstack.id,
                                props={"sourceUrl": fi5.url(T1), "pat": "pat", "selectedColumns": [F_NAME],
                                       "fieldNames": {F_NAME: ["Name"]}}))
        self.db.add(ComponentV2(link="lg-names", title="l", type=AIRTABLE_WIDGET_TYPE,
                                gridstack_id=self.root_gridstack.id,
                                props={"sourceUrl": fi5.url(T1), "pat": "pat", "selectedColumns": ["Name"]}))
        self.db.commit()
        code, out = self.reverse(apply=True)
        self.assertEqual(code, 1)
        self.assertIn("[failed] link=lg-ids", out)
        self.assertIn("legacy widget (data in props) holding IDs: not written", out)
        self.assertIn("[unchanged] link=lg-names", out)
        self.assertIn("legacy widgets (data in props): 2", out)
        props = self.db.query(ComponentV2).filter(ComponentV2.link == "lg-ids").first().props
        self.assertEqual(props["selectedColumns"], [F_NAME])
        self.assertEqual(self.airtable.total_calls, 0)

    def test_reverse_conditional_write_retries_once(self) -> None:
        from app.services.airtable_field_id_sync import _conditional_write
        from scripts import airtable_field_ids_to_names as script

        self.id_widget("rt-1")
        effects = [False]

        def _once_lost(db, row_id, as_read, new):
            if effects:
                return effects.pop()
            return _conditional_write(db, row_id, as_read, new)

        with mock.patch.object(script, "_conditional_write", side_effect=_once_lost) as write:
            code, out = self.reverse(apply=True)
        self.assertEqual(code, 0)
        self.assertEqual(write.call_count, 2)
        self.assertIn("[reverted] link=rt-1", out)
        self.assertEqual(self.content("rt-1")["selectedColumns"], ["Name", "Amount"])

        self.id_widget("rt-2")
        with mock.patch.object(script, "_conditional_write", return_value=False) as write:
            code, out = self.reverse(apply=True, link="rt-2")
        self.assertEqual(code, 1)
        self.assertEqual(write.call_count, 2)
        self.assertIn("[locked] link=rt-2", out)
        self.assertIn("the row kept changing", out)


if __name__ == "__main__":
    unittest.main()
