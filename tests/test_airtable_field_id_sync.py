"""FI-2 of plan_airtable_field_ids_2026-11-26.md: the server's own write of a
widget's field IDs (§4.5), and the places it touches.

* `PlanFieldIdSyncTests`: the pure half of `sync_field_ids` (conversion
  behind `AIRTABLE_FIELD_ID_CONVERSION`, `fieldNames`, the token record).
* `SyncFieldIdsTests`: `sync_field_ids` against an in-memory SQLite v2
  schema: the conditional write and its retry, the lock rule per trigger,
  legacy and broken widgets, the fresh-read rule.
* `EditLockProbeTests`: `edit_lock_service.is_edit_locked`.
* `CanvasSaveTranslationTests`: F12 in the canvas save, `fieldNames`
  protected, the client-facing data without it, the signature unchanged.
* `ConfigRouteTests`: `field_names` on the config GET, `fieldNames` refused
  by the config PUT, the config-save trigger, the table change.
* `AgentIndexQueueTests`: the server-side re-index request.

Airtable is never called: `sync_field_ids` takes a fake field list reader,
and the config route's reader (`read_field_list_for_sync`) is mocked.
Same self-contained fixture convention as `test_airtable_program_filter.py`.
"""

from __future__ import annotations

import copy
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg2://validation:validation@localhost/validation",
)
os.environ.setdefault(
    "DATABASE_URL_V2",
    "postgresql+psycopg2://validation:validation@localhost/validation_v2",
)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-airtable-field-id-sync-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2, get_db_v2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.gridstack import GridstackV2  # noqa: E402
from app.db_v2.models.hub import HubV2  # noqa: E402
from app.db_v2.models.page_content import PageContentV2  # noqa: E402
from app.db_v2.models.resource_grant import NODE_COLUMNS, ResourceGrantV2  # noqa: E402
from app.db_v2.models.tab import TabV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.helpers.airtable_field_ids import (  # noqa: E402
    FIELD_NAMES_KEY,
    FieldInfo,
    FieldList,
)
from app.main import create_app  # noqa: E402
from app.services import airtable_field_id_sync as sync_module  # noqa: E402
from app.services.agent_index_queue import queue_component_reindex  # noqa: E402
from app.services.airtable_field_id_sync import (  # noqa: E402
    CONVERTED,
    FAILED,
    LOCKED,
    MISSING,
    NO_PERMISSION,
    RENAMED,
    UNCHANGED,
    SyncTrigger,
    plan_field_id_sync,
    sync_field_ids,
)
from app.services.edit_lock_service import acquire, is_edit_locked  # noqa: E402
from app.services.gridstack_service import (  # noqa: E402
    AIRTABLE_PROTECTED_DATA_FIELDS,
    AIRTABLE_WIDGET_TYPE,
    _apply_airtable_protection,
    _component_persistence_signature,
    _raw_component_data,
    _write_component_data,
    airtable_table_of,
    create_tab_v2,
    get_airtable_component_bundle,
    get_airtable_component_config,
    update_tab_content_v2,
)
from app.services.nav_tab_service import create_nav_tab_v2, get_nav_tab_by_document_id  # noqa: E402

# plan_airtable_pat_encryption_2026-12-08.md (P2): this module runs with an
# encryption key; `ConfigRouteNoKeyTests` re-runs ConfigRouteTests with no key and the flag on
# (today's behaviour, tokens in clear).
from tests import _pat_keys as pat_keys  # noqa: E402

setUpModule, tearDownModule = pat_keys.module_key_fixtures()

URL = "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwFAKE00000000CC"
NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)
CONVERSION_ON = {"AIRTABLE_FIELD_ID_CONVERSION": "true"}
CONVERSION_OFF = {"AIRTABLE_FIELD_ID_CONVERSION": "false"}


def fid(tag: str) -> str:
    return ("fld" + tag + "0" * 14)[:17]


NAME, STATUS, AMOUNT, EMAIL, EXTRA = fid("Name"), fid("Status"), fid("Amount"), fid("Email"), fid("Extra")


def field_list(*pairs: tuple[str, str]) -> FieldList:
    return FieldList(FieldInfo(id=f, name=n) for f, n in pairs)


FULL = field_list((NAME, "Name"), (STATUS, "Status"), (AMOUNT, "Amount"), (EMAIL, "Email"))


def table_data(**extra) -> dict:
    """A Table holding names, as every widget does before the conversion."""
    return {
        "title": "Grants",
        "sourceUrl": URL,
        "pat": "patTOKEN.secret",
        "selectedColumns": ["Name", "Status"],
        "defaultSort": {"field": "Amount", "direction": "desc"},
        "filters": {"type": "group", "conjunction": "and", "items": [
            {"type": "condition", "field": "Status", "operator": "eq", "value": "Active"},
        ]},
        "personalizeEnabled": True,
        "personalizeColumn": "Email",
        "viewConfig": {"sort": "asc"},
        **extra,
    }


def converted_data(**extra) -> dict:
    data = table_data()
    data.update(
        selectedColumns=[NAME, STATUS],
        defaultSort={"field": AMOUNT, "direction": "desc"},
        filters={"type": "group", "conjunction": "and", "items": [
            {"type": "condition", "field": STATUS, "operator": "eq", "value": "Active"},
        ]},
        personalizeColumn=EMAIL,
    )
    data[FIELD_NAMES_KEY] = {
        NAME: ["Name"], STATUS: ["Status"], AMOUNT: ["Amount"], EMAIL: ["Email"],
    }
    data.update(extra)
    return data


class FakeReader:
    """A `read_field_list` that records its calls."""

    def __init__(self, result=(FULL, "ok")):
        self.result = result
        self.calls: list[tuple] = []

    def __call__(self, base_id, table_id, api_key, fresh):
        self.calls.append((base_id, table_id, api_key, fresh))
        return self.result


# ══════════════════════════════════════════════════════════════════════
#   Pure half
# ══════════════════════════════════════════════════════════════════════


class PlanFieldIdSyncTests(unittest.TestCase):
    def test_conversion_on_converts_every_reference_and_nothing_else(self) -> None:
        data = table_data()
        before = copy.deepcopy(data)
        new, result = plan_field_id_sync("airtable", data, FULL, "ok", convert=True)
        self.assertEqual(data, before, "input must not be mutated")
        self.assertEqual(result.outcome, CONVERTED)
        self.assertTrue(result.written)
        self.assertEqual(new, converted_data())
        self.assertFalse(result.labels_changed)

    def test_conversion_off_converts_nothing_but_fills_field_names(self) -> None:
        data = table_data()
        new, result = plan_field_id_sync("airtable", data, FULL, "ok", convert=False)
        self.assertEqual(result.outcome, RENAMED)
        self.assertEqual({k: v for k, v in new.items() if k != FIELD_NAMES_KEY}, data)
        self.assertEqual(new[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])

    def test_converting_twice_changes_nothing(self) -> None:
        new, _ = plan_field_id_sync("airtable", table_data(), FULL, "ok", convert=True)
        again, result = plan_field_id_sync("airtable", new, FULL, "ok", convert=True)
        self.assertIsNone(again)
        self.assertEqual(result.outcome, UNCHANGED)
        self.assertFalse(result.written)

    def test_a_name_the_list_lacks_stays_a_name(self) -> None:
        fl = field_list((NAME, "Name"), (STATUS, "Status"), (EMAIL, "Email"))
        new, result = plan_field_id_sync("airtable", table_data(), fl, "ok", convert=True)
        self.assertEqual(new["defaultSort"]["field"], "Amount")
        self.assertEqual(new["selectedColumns"], [NAME, STATUS])
        self.assertEqual([m.name for m in result.missing], ["Amount"])
        self.assertEqual(result.outcome, CONVERTED)

    def test_a_rename_writes_only_field_names(self) -> None:
        renamed = field_list((NAME, "Name"), (STATUS, "State"), (AMOUNT, "Amount"), (EMAIL, "Email"))
        data = converted_data()
        new, result = plan_field_id_sync("airtable", data, renamed, "ok", convert=True)
        self.assertEqual(result.outcome, RENAMED)
        self.assertTrue(result.labels_changed)
        self.assertTrue(result.reindex_needed)
        self.assertEqual(new[FIELD_NAMES_KEY][STATUS], ["State", "Status"])
        self.assertEqual(
            {k: v for k, v in new.items() if k != FIELD_NAMES_KEY},
            {k: v for k, v in data.items() if k != FIELD_NAMES_KEY},
        )

    def test_older_names_go_when_the_id_is_no_longer_used(self) -> None:
        data = converted_data(selectedColumns=[NAME])
        data[FIELD_NAMES_KEY][STATUS] = ["State", "Status"]
        data["filters"] = []
        new, result = plan_field_id_sync("airtable", data, FULL, "ok", convert=True)
        self.assertNotIn(STATUS, new[FIELD_NAMES_KEY])
        self.assertEqual(result.outcome, RENAMED)

    def test_nothing_to_write_with_a_missing_field_is_missing(self) -> None:
        fl = field_list((NAME, "Name"), (AMOUNT, "Amount"), (EMAIL, "Email"))
        data = converted_data()
        new, result = plan_field_id_sync("airtable", data, fl, "ok", convert=True)
        self.assertIsNone(new, "a deleted field keeps its last known name")
        self.assertEqual(result.outcome, MISSING)
        self.assertEqual({m.field_id for m in result.missing}, {STATUS})

    def test_no_permission_removes_field_names_from_a_widget_holding_names(self) -> None:
        data = table_data(**{FIELD_NAMES_KEY: {NAME: ["Name"]}})
        new, result = plan_field_id_sync("airtable", data, None, "no_permission", convert=True)
        self.assertEqual(result.outcome, NO_PERMISSION)
        self.assertTrue(result.written)
        self.assertEqual(new, table_data())

    def test_no_permission_keeps_field_names_on_a_widget_holding_ids(self) -> None:
        new, result = plan_field_id_sync("airtable", converted_data(), None, "no_permission", convert=True)
        self.assertIsNone(new)
        self.assertEqual(result.outcome, NO_PERMISSION)
        # No record to remove: nothing to write either.
        new, _ = plan_field_id_sync("airtable", table_data(), None, "no_permission", convert=True)
        self.assertIsNone(new)

    def test_a_failed_read_writes_nothing(self) -> None:
        for status in ("failed", "unavailable", "cache_disabled"):
            with self.subTest(status=status):
                new, result = plan_field_id_sync(
                    "airtable", table_data(**{FIELD_NAMES_KEY: {NAME: ["Name"]}}), None, status, convert=True
                )
                self.assertIsNone(new)
                self.assertEqual(result.outcome, FAILED)

    def test_every_field_table_keeps_every_current_name(self) -> None:
        fl = field_list((NAME, "Name"), (STATUS, "Status"), (EXTRA, "Extra"))
        data = {"sourceUrl": URL, "pat": "p", "selectedColumns": [], "filters": [
            {"field": "Status", "operator": "eq", "value": "A"},
        ]}
        new, _ = plan_field_id_sync("airtable", data, fl, "ok", convert=True)
        self.assertEqual(new[FIELD_NAMES_KEY], {STATUS: ["Status"], NAME: ["Name"], EXTRA: ["Extra"]})
        # A Metric or Chart never does.
        new, _ = plan_field_id_sync("airtable_metric", {**data, "aggregation": "count"}, fl, "ok", convert=True)
        self.assertEqual(new[FIELD_NAMES_KEY], {STATUS: ["Status"]})

    def test_a_widget_with_no_reference_still_gets_the_record(self) -> None:
        data = {"sourceUrl": URL, "pat": "p", "aggregation": "count"}
        new, result = plan_field_id_sync("airtable_metric", data, FULL, "ok", convert=True)
        self.assertEqual(new[FIELD_NAMES_KEY], {})
        self.assertEqual(result.outcome, RENAMED)


# ══════════════════════════════════════════════════════════════════════
#   DB fixture
# ══════════════════════════════════════════════════════════════════════


class _CanvasFixture(unittest.TestCase):
    LINK = "fi2-widget"

    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        BaseV2.metadata.create_all(self.engine)
        self._session_factory = sessionmaker(bind=self.engine)
        self.db = self._session_factory()
        self.db.add(HubV2(document_id="hub-doc"))
        self.db.commit()

        nav = create_nav_tab_v2(self.db, title="Nav FI2")
        self.nav_id = get_nav_tab_by_document_id(self.db, nav["documentId"]).id
        self.root = create_tab_v2(self.db, title="Root FI2", nav_tab_id=self.nav_id)
        self.root_tab_id = (
            self.db.query(TabV2).filter(TabV2.document_id == self.root["documentId"]).first().id
        )
        self.gridstack = (
            self.db.query(GridstackV2)
            .filter(GridstackV2.parent_tab_id == self.root_tab_id, GridstackV2.parent_id.is_(None))
            .first()
        )
        self.component_id = self._widget(self.LINK, table_data(), gridstack_id=self.gridstack.id)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def _widget(self, link: str, data: dict | None, *, gridstack_id: int, type_: str = AIRTABLE_WIDGET_TYPE) -> int:
        component = ComponentV2(link=link, title=link, type=type_, gridstack_id=gridstack_id)
        self.db.add(component)
        self.db.commit()
        if data is not None:
            _write_component_data(self.db, component, data)
            self.db.commit()
        return component.id

    def _stored(self, link: str | None = None) -> dict:
        self.db.expire_all()
        component = self.db.query(ComponentV2).filter(ComponentV2.link == (link or self.LINK)).first()
        return dict(_raw_component_data(self.db, component))

    def _set_stored(self, data: dict, link: str | None = None) -> None:
        component = self.db.query(ComponentV2).filter(ComponentV2.link == (link or self.LINK)).first()
        _write_component_data(self.db, component, data)
        self.db.commit()

    def _sync(self, trigger=SyncTrigger.JOB, reader=None, **kwargs):
        reader = reader or FakeReader()
        result = sync_field_ids(self.db, self.LINK, trigger=trigger, read_field_list=reader, **kwargs)
        return result, reader


# ══════════════════════════════════════════════════════════════════════
#   sync_field_ids
# ══════════════════════════════════════════════════════════════════════


class SyncFieldIdsTests(_CanvasFixture):
    def test_setting_on_converts_and_fills_field_names(self) -> None:
        with mock.patch.dict(os.environ, CONVERSION_ON):
            result, reader = self._sync()
        self.assertEqual(result.outcome, CONVERTED)
        self.assertEqual(self._stored(), converted_data())
        self.assertEqual(reader.calls, [("appFAKE00000000AA", "tblFAKE00000000BB", "patTOKEN.secret", True)])

    def test_setting_off_converts_nothing_and_still_fills_field_names(self) -> None:
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            result, _ = self._sync()
        self.assertEqual(result.outcome, RENAMED)
        stored = self._stored()
        self.assertEqual(stored["selectedColumns"], ["Name", "Status"])
        self.assertEqual(stored["personalizeColumn"], "Email")
        self.assertEqual(stored[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])

    def test_setting_absent_is_off(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIRTABLE_FIELD_ID_CONVERSION", None)
            self._sync()
        self.assertEqual(self._stored()["selectedColumns"], ["Name", "Status"])

    def test_a_second_run_writes_nothing(self) -> None:
        with mock.patch.dict(os.environ, CONVERSION_ON):
            self._sync()
            component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
            before = _component_persistence_signature(self.db, component)
            with mock.patch.object(sync_module, "_conditional_write") as write:
                result, reader = self._sync()
        write.assert_not_called()
        self.assertEqual(result.outcome, UNCHANGED)
        # The widget has a record now: cache-first.
        self.assertEqual(reader.calls[0][3], False)
        self.assertEqual(_component_persistence_signature(self.db, component), before)

    def test_force_fresh_reads_live_even_with_a_record(self) -> None:
        self._set_stored(converted_data())
        _, reader = self._sync(force_fresh=True)
        self.assertTrue(reader.calls[0][3])

    def test_only_the_settings_and_field_names_are_written(self) -> None:
        with mock.patch.dict(os.environ, CONVERSION_ON):
            self._sync()
        stored = self._stored()
        for key in ("title", "sourceUrl", "pat", "personalizeEnabled", "viewConfig"):
            self.assertEqual(stored[key], table_data()[key])

    def test_no_permission_on_a_widget_holding_names_removes_field_names(self) -> None:
        self._set_stored(table_data(**{FIELD_NAMES_KEY: {NAME: ["Name"]}}))
        result, _ = self._sync(reader=FakeReader((None, "no_permission")))
        self.assertEqual(result.outcome, NO_PERMISSION)
        self.assertNotIn(FIELD_NAMES_KEY, self._stored())

    def test_no_permission_on_a_widget_holding_ids_keeps_field_names(self) -> None:
        self._set_stored(converted_data())
        result, _ = self._sync(reader=FakeReader((None, "no_permission")))
        self.assertEqual(result.outcome, NO_PERMISSION)
        self.assertEqual(self._stored(), converted_data())

    def test_no_token_or_no_table_fails_without_a_read(self) -> None:
        for data in (table_data(pat=""), table_data(sourceUrl="https://airtable.com/nothing")):
            with self.subTest(data=data["pat"] or data["sourceUrl"]):
                self._set_stored(data)
                result, reader = self._sync()
                self.assertEqual(result.outcome, FAILED)
                self.assertEqual(reader.calls, [])

    def test_legacy_props_widget_fails(self) -> None:
        legacy = ComponentV2(
            link="legacy-props", title="L", type=AIRTABLE_WIDGET_TYPE,
            gridstack_id=self.gridstack.id, props=table_data(),
        )
        self.db.add(legacy)
        self.db.commit()
        reader = FakeReader()
        result = sync_field_ids(self.db, "legacy-props", trigger=SyncTrigger.JOB, read_field_list=reader)
        self.assertEqual(result.outcome, FAILED)
        self.assertEqual(reader.calls, [])

    def test_unknown_link_and_other_types_fail(self) -> None:
        self._widget("a-note", {"content": []}, gridstack_id=self.gridstack.id, type_="banner")
        for link in ("no-such-link", "a-note"):
            result = sync_field_ids(self.db, link, trigger=SyncTrigger.JOB, read_field_list=FakeReader())
            self.assertEqual(result.outcome, FAILED)

    def test_the_trigger_must_be_a_sync_trigger(self) -> None:
        with self.assertRaises(TypeError):
            sync_field_ids(self.db, self.LINK, trigger="job", read_field_list=FakeReader())

    # -- the conditional write ------------------------------------------------

    def _concurrent_save(self, changes: dict) -> None:
        """Another request's canvas save, committed in between."""
        other = self._session_factory()
        try:
            component = other.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
            data = dict(_raw_component_data(other, component))
            data.update(changes)
            _write_component_data(other, component, data)
            other.commit()
        finally:
            other.close()

    def test_a_concurrent_save_is_kept_and_the_retry_converts_it(self) -> None:
        real_write = sync_module._conditional_write
        calls = []

        def _write_after_a_concurrent_save(db, pc_id, as_read, new):
            calls.append(1)
            if len(calls) == 1:
                # An old tab saved names and a new column in between.
                self._concurrent_save({"selectedColumns": ["Name", "Status", "Amount"], "note": "x"})
            return real_write(db, pc_id, as_read, new)

        with mock.patch.dict(os.environ, CONVERSION_ON), mock.patch.object(
            sync_module, "_conditional_write", _write_after_a_concurrent_save
        ):
            result, reader = self._sync()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(reader.calls), 1, "the retry reuses the list")
        self.assertEqual(result.outcome, CONVERTED)
        stored = self._stored()
        self.assertEqual(stored["selectedColumns"], [NAME, STATUS, AMOUNT])
        self.assertEqual(stored["note"], "x")
        self.assertIn(FIELD_NAMES_KEY, stored)

    def test_the_conditional_write_refuses_a_changed_row(self) -> None:
        self._concurrent_save({})  # make sure the row exists as stored
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        row = self.db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
        as_read = copy.deepcopy(row.content)
        self._concurrent_save({"note": "changed"})
        self.assertFalse(sync_module._conditional_write(self.db, row.id, as_read, {"x": 1}))
        self.db.rollback()
        self.assertEqual(self._stored()["note"], "changed")
        fresh = copy.deepcopy(self._stored())
        self.assertTrue(sync_module._conditional_write(self.db, row.id, fresh, {**fresh, "y": 2}))
        self.db.commit()
        self.assertEqual(self._stored()["y"], 2)

    def test_a_row_that_keeps_changing_gives_up_as_locked(self) -> None:
        real_write = sync_module._conditional_write
        counter = iter(range(100))

        def _always_concurrent(db, pc_id, as_read, new):
            self._concurrent_save({"note": f"save {next(counter)}"})
            return real_write(db, pc_id, as_read, new)

        with mock.patch.dict(os.environ, CONVERSION_ON), mock.patch.object(
            sync_module, "_conditional_write", _always_concurrent
        ):
            result, _ = self._sync()
        self.assertEqual(result.outcome, LOCKED)
        stored = self._stored()
        self.assertEqual(stored["note"], "save 1")
        self.assertEqual(stored["selectedColumns"], ["Name", "Status"], "nothing of the sync was written")
        self.assertNotIn(FIELD_NAMES_KEY, stored)

    # -- the lock rule --------------------------------------------------------

    def test_the_job_and_a_background_read_skip_under_an_ancestor_lock(self) -> None:
        acquire(self.db, ("tab", self.root_tab_id), "editor@example.com")
        self.db.commit()
        for trigger in (SyncTrigger.JOB, SyncTrigger.BACKGROUND_READ):
            with self.subTest(trigger=trigger), mock.patch.dict(os.environ, CONVERSION_ON):
                result, reader = self._sync(trigger=trigger)
                self.assertEqual(result.outcome, LOCKED)
                self.assertEqual(reader.calls, [], "no Airtable read while skipped")
                self.assertEqual(self._stored(), table_data())

    def test_the_job_skips_under_the_widgets_own_lock(self) -> None:
        acquire(self.db, ("component", self.component_id), "editor@example.com")
        self.db.commit()
        result, _ = self._sync(trigger=SyncTrigger.JOB)
        self.assertEqual(result.outcome, LOCKED)

    def test_the_config_save_runs_under_the_lock(self) -> None:
        acquire(self.db, ("tab", self.root_tab_id), "editor@example.com")
        self.db.commit()
        with mock.patch.dict(os.environ, CONVERSION_ON):
            result, _ = self._sync(trigger=SyncTrigger.CONFIG_SAVE)
        self.assertEqual(result.outcome, CONVERTED)
        self.assertEqual(self._stored(), converted_data())

    def test_a_stale_lock_does_not_skip(self) -> None:
        tab = self.db.query(TabV2).filter(TabV2.id == self.root_tab_id).first()
        tab.locked, tab.locked_by = True, "gone@example.com"
        tab.locked_at = datetime.now(timezone.utc) - timedelta(days=2)
        tab.lock_token = "old"
        self.db.commit()
        result, _ = self._sync(trigger=SyncTrigger.JOB)
        self.assertNotEqual(result.outcome, LOCKED)


class EditLockProbeTests(_CanvasFixture):
    def test_free_widget(self) -> None:
        self.assertFalse(is_edit_locked(self.db, ("component", self.component_id)))

    def test_own_lock_and_ancestor_lock(self) -> None:
        acquire(self.db, ("component", self.component_id), "a@example.com")
        self.db.commit()
        self.assertTrue(is_edit_locked(self.db, ("component", self.component_id)))

    def test_sub_grid_lock_covers_its_widgets(self) -> None:
        sub = GridstackV2(
            document_id="sub-doc", name="Sub", parent_tab_id=self.root_tab_id,
            parent_id=self.gridstack.id,
        )
        self.db.add(sub)
        self.db.commit()
        inner = self._widget("inner-widget", table_data(), gridstack_id=sub.id)
        self.assertFalse(is_edit_locked(self.db, ("component", inner)))
        acquire(self.db, ("gridstack", sub.id), "a@example.com")
        self.db.commit()
        self.assertTrue(is_edit_locked(self.db, ("component", inner)))
        # A widget outside the sub-grid is not covered by it.
        self.assertFalse(is_edit_locked(self.db, ("component", self.component_id)))

    def test_a_nav_tab_lock_is_structure_only(self) -> None:
        acquire(self.db, ("nav_tab", self.nav_id), "a@example.com")
        self.db.commit()
        self.assertFalse(is_edit_locked(self.db, ("component", self.component_id)))


# ══════════════════════════════════════════════════════════════════════
#   Canvas save (F12) and the protected field
# ══════════════════════════════════════════════════════════════════════


class CanvasSaveTranslationTests(_CanvasFixture):
    def _save(self, data: dict, *, extra_widgets: dict | None = None):
        layout = {"x": 0, "y": 0, "w": 3, "h": 3, "type": AIRTABLE_WIDGET_TYPE}
        widgets = {str(self.component_id): {"type": AIRTABLE_WIDGET_TYPE, "title": self.LINK, "data": data}}
        widgets.update(extra_widgets or {})
        content = {
            "schemaVersion": 2,
            "layout": [{"id": key, **layout} for key in widgets],
            "widgets": widgets,
        }
        return update_tab_content_v2(self.db, self.root["documentId"], content)

    def _client_data(self, response: dict) -> dict:
        return response["content"]["widgets"][str(self.component_id)]["data"]

    def test_field_names_is_protected(self) -> None:
        self.assertIn(FIELD_NAMES_KEY, AIRTABLE_PROTECTED_DATA_FIELDS)

    def test_the_canvas_save_cannot_write_field_names(self) -> None:
        self._set_stored(converted_data())
        tampered = {**converted_data(), FIELD_NAMES_KEY: {STATUS: ["Owner"]}}
        tampered.pop("pat")
        self._save(tampered)
        self.assertEqual(self._stored()[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])
        # Nor bring one in when none is stored, old widget or new.
        self._set_stored(table_data())
        self._save({**table_data(), FIELD_NAMES_KEY: {STATUS: ["Status"]}})
        self.assertNotIn(FIELD_NAMES_KEY, self._stored())
        self._save(
            {**converted_data()},
            extra_widgets={"new-one": {
                "type": AIRTABLE_WIDGET_TYPE, "link": "fi2-new",
                "data": {"selectedColumns": ["Name"], FIELD_NAMES_KEY: {NAME: ["Name"]}},
            }},
        )
        new_row = (
            self.db.query(ComponentV2)
            .filter(ComponentV2.gridstack_id == self.gridstack.id, ComponentV2.id != self.component_id)
            .filter(ComponentV2.type == AIRTABLE_WIDGET_TYPE)
            .one()
        )
        self.assertNotIn(FIELD_NAMES_KEY, _raw_component_data(self.db, new_row))

    def test_the_client_never_sees_field_names(self) -> None:
        self._set_stored(converted_data())
        response = self._save({k: v for k, v in converted_data().items() if k != "pat"})
        data = self._client_data(response)
        self.assertNotIn(FIELD_NAMES_KEY, data)
        self.assertNotIn("pat", data)
        self.assertEqual(data["selectedColumns"], [NAME, STATUS])

    def test_an_old_tabs_names_are_stored_as_ids_with_the_signature_unchanged(self) -> None:
        stored = converted_data()
        stored[FIELD_NAMES_KEY][STATUS] = ["State", "Status"]
        self._set_stored(stored)
        # A current tab's save first, so the layout is settled.
        self._save({k: v for k, v in stored.items() if k not in ("pat", FIELD_NAMES_KEY)})
        self.assertEqual(self._stored(), stored)
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        before = _component_persistence_signature(self.db, component)
        old_tab = table_data()  # names, "Status" being an older name now
        old_tab.pop("pat")
        for conversion in (CONVERSION_ON, CONVERSION_OFF):
            with self.subTest(conversion=conversion), mock.patch.dict(os.environ, conversion):
                response = self._save(old_tab)
                self.assertEqual(self._stored(), stored)
                self.db.expire_all()
                self.assertEqual(_component_persistence_signature(self.db, component), before)
                self.assertNotIn(
                    {"component_id": self.component_id, "action": "upsert"},
                    response["search_updates"],
                )

    def test_an_unknown_name_stays_a_name(self) -> None:
        self._set_stored(converted_data())
        with mock.patch.dict(os.environ, CONVERSION_ON):
            self._save({**converted_data(), "selectedColumns": [NAME, "Brand New"]})
        self.assertEqual(self._stored()["selectedColumns"], [NAME, "Brand New"])

    def test_setting_off_translates_only_to_ids_already_stored(self) -> None:
        # Converted except the sort; fieldNames knows Amount.
        stored = converted_data(defaultSort={"field": "Amount", "direction": "desc"})
        self._set_stored(stored)
        incoming = {**stored, "drilldownFields": ["Amount", "Status"]}
        incoming.pop("pat")
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            self._save(incoming)
        out = self._stored()
        self.assertEqual(out["drilldownFields"], ["Amount", STATUS])
        self.assertEqual(out["defaultSort"]["field"], "Amount")
        with mock.patch.dict(os.environ, CONVERSION_ON):
            self._save(incoming)
        self.assertEqual(self._stored()["drilldownFields"], [AMOUNT, STATUS])

    def test_a_widget_holding_names_keeps_names_while_the_setting_is_off(self) -> None:
        self._set_stored(table_data(**{FIELD_NAMES_KEY: converted_data()[FIELD_NAMES_KEY]}))
        incoming = table_data()
        incoming.pop("pat")
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            self._save(incoming)
        self.assertEqual(self._stored()["selectedColumns"], ["Name", "Status"])

    OTHER_TABLE = "https://airtable.com/appFAKE00000000AA/tblOTHER0000000BB"
    OTHER_BASE = "https://airtable.com/appOTHER0000000AA/tblFAKE00000000BB"

    def test_a_draft_on_another_table_keeps_the_stored_field_settings(self) -> None:
        # GF-1 guard (D2): while the stored link names the old table, a draft
        # on another base or table (a rejected config PUT, an old tab, another
        # client) never stores its field settings: cleared or picked on the
        # new table, they would leave the old table unfiltered or name fields
        # it lacks. The stored ones stay, untouched.
        draft = {
            **table_data(),
            "selectedColumns": ["Status", "Brand New"],
            "filters": [],
            "sumField": "Amount",
        }
        draft.pop("pat")
        draft.pop("defaultSort")
        for url in (self.OTHER_TABLE, self.OTHER_BASE):
            for conversion in (CONVERSION_ON, CONVERSION_OFF):
                with self.subTest(url=url, conversion=conversion), mock.patch.dict(os.environ, conversion):
                    self._set_stored(converted_data())
                    self._save({**draft, "sourceUrl": url, "title": "Renamed"})
                    out = self._stored()
                    expected = converted_data()
                    for key in ("selectedColumns", "filters", "defaultSort", "personalizeColumn"):
                        self.assertEqual(out[key], expected[key], key)
                    self.assertNotIn("sumField", out)
                    # The draft's URL is only read, never stored from here.
                    self.assertEqual(out["sourceUrl"], URL)
                    self.assertEqual(out[FIELD_NAMES_KEY], expected[FIELD_NAMES_KEY])
                    # Everything that is not a field setting saves as usual.
                    self.assertEqual(out["title"], "Renamed")

    def test_a_blank_draft_link_is_stored_as_sent_and_not_translated(self) -> None:
        # A link being typed is no table change: as before the guard.
        draft = {**table_data(), "selectedColumns": ["Status", "Brand New"], "sourceUrl": ""}
        draft.pop("pat")
        for conversion in (CONVERSION_ON, CONVERSION_OFF):
            with self.subTest(conversion=conversion), mock.patch.dict(os.environ, conversion):
                self._set_stored(converted_data())
                self._save(draft)
                out = self._stored()
                self.assertEqual(out["selectedColumns"], ["Status", "Brand New"])
                self.assertEqual(out["defaultSort"]["field"], "Amount")
                self.assertEqual(out["sourceUrl"], URL)

    def test_a_blank_stored_link_stores_the_draft_as_sent(self) -> None:
        # A widget with no link yet has no table to protect.
        self._set_stored(table_data(sourceUrl=""))
        draft = {**table_data(), "selectedColumns": ["Status", "Brand New"], "sourceUrl": self.OTHER_TABLE}
        draft.pop("pat")
        self._save(draft)
        out = self._stored()
        self.assertEqual(out["selectedColumns"], ["Status", "Brand New"])
        self.assertEqual(out["sourceUrl"], "")

    def test_the_component_content_write_has_the_same_guard(self) -> None:
        # `update_component_content` (the per-component endpoint) and the
        # canvas save share `_apply_airtable_protection`.
        stored = converted_data()
        draft = {**table_data(), "selectedColumns": [], "filters": [], "sourceUrl": self.OTHER_TABLE}
        draft.pop("pat")
        out = _apply_airtable_protection(stored, draft)
        self.assertEqual(out["selectedColumns"], stored["selectedColumns"])
        self.assertEqual(out["filters"], stored["filters"])
        self.assertEqual(out["sourceUrl"], URL)
        # New widget (nothing stored): stored as sent.
        out = _apply_airtable_protection(None, draft)
        self.assertEqual(out["selectedColumns"], [])
        self.assertNotIn("sourceUrl", out)

    def test_a_draft_on_the_same_table_or_without_a_url_is_translated(self) -> None:
        other_view = "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwOTHER0000000CC"
        draft = table_data()
        draft.pop("pat")
        without_url = {k: v for k, v in draft.items() if k != "sourceUrl"}
        for incoming in (draft, {**draft, "sourceUrl": other_view}, without_url):
            with self.subTest(url=incoming.get("sourceUrl")), mock.patch.dict(os.environ, CONVERSION_ON):
                self._set_stored(converted_data())
                self._save(incoming)
                self.assertEqual(self._stored()["selectedColumns"], [NAME, STATUS])

    def test_bundle_field_names(self) -> None:
        self.assertIsNone(get_airtable_component_bundle(self.db, self.LINK).field_names)
        self._set_stored(converted_data())
        self.db.expire_all()
        bundle = get_airtable_component_bundle(self.db, self.LINK)
        self.assertEqual(bundle.field_names, converted_data()[FIELD_NAMES_KEY])
        self.assertNotIn(FIELD_NAMES_KEY, bundle.data)
        self._set_stored({**converted_data(), FIELD_NAMES_KEY: {}})
        self.db.expire_all()
        self.assertEqual(get_airtable_component_bundle(self.db, self.LINK).field_names, {})


# ══════════════════════════════════════════════════════════════════════
#   Config routes
# ══════════════════════════════════════════════════════════════════════


class ConfigRouteTests(_CanvasFixture):
    EDITOR = "editor@example.com"

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"ALLOWED_EMAIL_DOMAIN": "renphil.org,example.com"})
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        app = create_app()

        def _override_db():
            db = self._session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db_v2] = _override_db
        self.client = TestClient(app, raise_server_exceptions=False)

        user = UserV2(work_email=self.EDITOR, has_signed_in=True, created_at=NOW)
        self.db.add(user)
        self.db.commit()
        self.db.add(ResourceGrantV2(
            **{NODE_COLUMNS["component"]: self.component_id},
            user_id=user.id, level="edit", created_at=NOW,
        ))
        self.db.commit()

        for target in (
            "app.routers.airtable._warm_after_config_save",
        ):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        schema_ok = mock.patch(
            "app.services.airtable_service.AirtableService.check_schema_permission",
            return_value=True,
        )
        schema_ok.start()
        self.addCleanup(schema_ok.stop)
        self.reader = mock.AsyncMock(return_value=(FULL, "ok"))
        p = mock.patch(
            "app.services.airtable_service.AirtableService.read_field_list_for_sync", self.reader
        )
        p.start()
        self.addCleanup(p.stop)

    def _auth(self) -> dict:
        token = jwt.encode(
            {
                "sub": self.EDITOR, "name": "editor", "roles": [],
                "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
            },
            os.environ["JWT_SECRET_KEY"],
            algorithm=os.environ["JWT_ALGORITHM"],
        )
        return {"Authorization": f"Bearer {token}"}

    def _put(self, body: dict):
        token = acquire(self.db, ("tab", self.root_tab_id), self.EDITOR).token
        self.db.commit()
        return self.client.put(
            f"/data/airtable/component/{self.LINK}/config",
            json=body,
            headers={**self._auth(), "X-Edit-Tokens": token},
        )

    def test_config_get_shows_current_names_only(self) -> None:
        stored = converted_data()
        stored[FIELD_NAMES_KEY][STATUS] = ["State", "Status"]
        self._set_stored(stored)
        resp = self.client.get(f"/data/airtable/component/{self.LINK}/config", headers=self._auth())
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            resp.json()["field_names"],
            {NAME: "Name", STATUS: "State", AMOUNT: "Amount", EMAIL: "Email"},
        )
        self.assertNotIn(FIELD_NAMES_KEY, resp.json())

    def test_config_get_without_a_record_is_empty(self) -> None:
        self.assertEqual(get_airtable_component_config(self.db, self.LINK)["field_names"], {})

    def test_the_config_put_never_accepts_field_names(self) -> None:
        self._set_stored(converted_data())
        for key in (FIELD_NAMES_KEY, "field_names"):
            with self.subTest(key=key):
                resp = self._put({key: {STATUS: ["Owner"]}})
                self.assertEqual(resp.status_code, 422, resp.text)
                self.assertEqual(self._stored(), converted_data())
        self.reader.assert_not_called()

    def test_a_config_save_fills_field_names_with_a_fresh_read(self) -> None:
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            resp = self._put({"personalizeEnabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.reader.await_args.kwargs["fresh"], True)
        self.assertEqual(self.reader.await_args.kwargs["api_key"], "patTOKEN.secret")
        self.assertEqual(self._stored()[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])
        self.assertEqual(resp.json()["field_names"][EMAIL], "Email")
        self.assertEqual(resp.json()["personalizeColumn"], "Email", "setting off: still a name")
        self.assertEqual(
            resp.json()["search_updates"], [{"component_id": self.component_id, "action": "upsert"}]
        )

    def test_a_config_save_converts_while_the_setting_is_on(self) -> None:
        with mock.patch.dict(os.environ, CONVERSION_ON):
            resp = self._put({"personalizeEnabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["personalizeColumn"], EMAIL)
        self.assertEqual(self._stored(), converted_data())

    def test_a_widget_with_a_record_reads_cache_first_unless_the_token_changes(self) -> None:
        self._set_stored(converted_data())
        self._put({"personalizeEnabled": True})
        self.assertEqual(self.reader.await_args.kwargs["fresh"], False)
        self._put({"pat": "patNEW.token"})
        self.assertEqual(self.reader.await_args.kwargs["fresh"], True)
        self.assertEqual(self.reader.await_args.kwargs["api_key"], "patNEW.token")
        pat_keys.assert_stored_token(self, self._stored()["pat"], "patNEW.token")
        stored = self._stored()["pat"]
        self._put({"pat": "patNEW.token"})  # the same token again
        self.assertEqual(self.reader.await_args.kwargs["fresh"], False)
        self.assertEqual(self.reader.await_args.kwargs["api_key"], "patNEW.token")
        self.assertEqual(self._stored()["pat"], stored, "the same token keeps the stored bytes")

    def test_only_a_changed_token_is_read_past_a_recent_failure(self) -> None:
        self._put({"personalizeEnabled": True})  # no record yet: fresh
        self.assertEqual(self.reader.await_args.kwargs["fresh"], True)
        self.assertEqual(self.reader.await_args.kwargs["token_changed"], False)
        self._put({"pat": "patNEW.token"})
        self.assertEqual(self.reader.await_args.kwargs["token_changed"], True)

    def test_a_put_of_names_keeps_the_saved_ids(self) -> None:
        # A copy older than the conversion resends the two columns by NAME.
        # "Email" was renamed "Work Email" and a NEW field took the old name:
        # the email filter must stay on the original field (F6).
        new_email = fid("NewEmail")
        stored = converted_data(programFilterEnabled=True, programFilterColumn=STATUS)
        stored[FIELD_NAMES_KEY][EMAIL] = ["Work Email", "Email"]
        self.reader.return_value = (
            field_list(
                (NAME, "Name"), (STATUS, "Status"), (AMOUNT, "Amount"),
                (EMAIL, "Work Email"), (new_email, "Email"),
            ),
            "ok",
        )
        for conversion in (CONVERSION_ON, CONVERSION_OFF):
            with self.subTest(conversion=conversion), mock.patch.dict(os.environ, conversion):
                self._set_stored(stored)
                resp = self._put({"personalizeColumn": " Email ", "programFilterColumn": "Status"})
                self.assertEqual(resp.status_code, 200, resp.text)
                out = self._stored()
                self.assertEqual(out["personalizeColumn"], EMAIL)
                self.assertEqual(out["programFilterColumn"], STATUS)
                self.assertEqual(resp.json()["personalizeColumn"], EMAIL)

    def test_a_put_of_an_unknown_name_or_an_id_is_stored_as_sent(self) -> None:
        self._set_stored(converted_data())
        self.reader.return_value = (None, "failed")
        with mock.patch.dict(os.environ, CONVERSION_ON):
            self._put({"personalizeColumn": "Brand New"})
            self.assertEqual(self._stored()["personalizeColumn"], "Brand New")
            self._put({"personalizeColumn": AMOUNT})
            self.assertEqual(self._stored()["personalizeColumn"], AMOUNT)
            self._put({"personalizeColumn": None})
            self.assertIsNone(self._stored()["personalizeColumn"])

    def test_setting_off_a_put_of_names_creates_no_id(self) -> None:
        # A widget still holding names keeps names while the setting is off.
        self._set_stored(table_data(**{FIELD_NAMES_KEY: converted_data()[FIELD_NAMES_KEY]}))
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            self._put({"personalizeColumn": "Email"})
        self.assertEqual(self._stored()["personalizeColumn"], "Email")

    def test_a_put_of_names_with_a_table_change_is_not_translated(self) -> None:
        self._set_stored(converted_data())
        self.reader.return_value = (None, "failed")
        with mock.patch.dict(os.environ, CONVERSION_ON):
            self._put({
                "sourceUrl": "https://airtable.com/appFAKE00000000AA/tblOTHER0000000BB",
                "personalizeColumn": "Email",
            })
        self.assertEqual(self._stored()["personalizeColumn"], "Email")

    def test_a_new_token_drops_the_record_of_a_widget_holding_names(self) -> None:
        # The sync gets no answer (cache off, rate limit): the old token's
        # record must not stand for a token that has read nothing.
        names = table_data(**{FIELD_NAMES_KEY: converted_data()[FIELD_NAMES_KEY]})
        self.reader.return_value = (None, "failed")
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            self._set_stored(names)
            self._put({"pat": "patTOKEN.secret", "personalizeEnabled": True})  # the same token
            self.assertIn(FIELD_NAMES_KEY, self._stored())
            self._put({"pat": ""})  # "leave the token alone"
            self.assertIn(FIELD_NAMES_KEY, self._stored())
            self._put({"pat": "patNEW.token"})
            self.assertNotIn(FIELD_NAMES_KEY, self._stored())
            self._set_stored(names)
            self._put({"pat": None})  # cleared
            self.assertNotIn(FIELD_NAMES_KEY, self._stored())

    def test_a_new_token_keeps_the_names_of_a_widget_holding_ids(self) -> None:
        self._set_stored(converted_data())
        self.reader.return_value = (None, "failed")
        self._put({"pat": "patNEW.token"})
        self.assertEqual(self._stored()[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])

    def test_a_new_token_that_can_read_gets_its_record_back(self) -> None:
        self._set_stored(table_data(**{FIELD_NAMES_KEY: converted_data()[FIELD_NAMES_KEY]}))
        with mock.patch.dict(os.environ, CONVERSION_OFF):
            self._put({"pat": "patNEW.token"})
        self.assertEqual(self._stored()[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])

    def test_a_failed_sync_never_fails_the_save(self) -> None:
        self.reader.side_effect = RuntimeError("boom")
        resp = self._put({"personalizeColumn": "Email"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn(FIELD_NAMES_KEY, self._stored())

    def test_a_table_change_drops_field_names(self) -> None:
        self._set_stored(converted_data())
        self.reader.return_value = (None, "failed")
        other = "https://airtable.com/appFAKE00000000AA/tblOTHER0000000BB"
        resp = self._put({"sourceUrl": other})
        self.assertEqual(resp.status_code, 200, resp.text)
        stored = self._stored()
        self.assertNotIn(FIELD_NAMES_KEY, stored)
        self.assertEqual(stored["selectedColumns"], [NAME, STATUS], "the panel resets settings, not the server")
        self.assertEqual(resp.json()["field_names"], {})
        # The sync then reads the NEW table, live (no record any more).
        self.assertEqual(self.reader.await_args.kwargs["table_id"], "tblOTHER0000000BB")
        self.assertEqual(self.reader.await_args.kwargs["fresh"], True)

    def test_another_base_is_a_table_change_too(self) -> None:
        self._set_stored(converted_data())
        self.reader.return_value = (None, "failed")
        self._put({"sourceUrl": "https://airtable.com/appOTHER0000000AA/tblFAKE00000000BB"})
        self.assertNotIn(FIELD_NAMES_KEY, self._stored())

    def test_a_view_change_or_the_same_url_keeps_field_names(self) -> None:
        self._set_stored(converted_data())
        self.reader.return_value = (None, "failed")
        for url in (URL, "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwOTHER0000000CC?blocks=hide"):
            with self.subTest(url=url):
                self._put({"sourceUrl": url})
                self.assertEqual(self._stored()[FIELD_NAMES_KEY], converted_data()[FIELD_NAMES_KEY])

    def test_airtable_table_of(self) -> None:
        self.assertEqual(airtable_table_of(URL), ("appFAKE00000000AA", "tblFAKE00000000BB"))
        for bad in (None, "", "https://airtable.com/appFAKE00000000AA", 5):
            self.assertIsNone(airtable_table_of(bad))


class ConfigRouteNoKeyTests(pat_keys.NoKeyMixin, ConfigRouteTests):
    """ConfigRouteTests with no key and the flag on: tokens stored in clear."""


# ══════════════════════════════════════════════════════════════════════
#   Agent re-index
# ══════════════════════════════════════════════════════════════════════


class _Response:
    def __init__(self, status: int = 202):
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class AgentIndexQueueTests(unittest.IsolatedAsyncioTestCase):
    CONFIGURED = {"AGENT_API_URL": "https://agent.example.test/", "AGENT_SYNC_TOKEN": "sync-secret"}

    def _client(self, response=None, error=None):
        client = mock.Mock()
        client.post = mock.AsyncMock(return_value=response or _Response(), side_effect=error)
        return client

    async def test_posts_upserts_to_the_agent_job_endpoint(self) -> None:
        client = self._client()
        with mock.patch.dict(os.environ, self.CONFIGURED), mock.patch(
            "app.services.agent_index_queue.get_http_client", return_value=client
        ):
            ok = await queue_component_reindex([620, 620, 0, -1, True, "7", 621])
        self.assertTrue(ok)
        client.post.assert_awaited_once()
        args, kwargs = client.post.await_args
        self.assertEqual(args[0], "https://agent.example.test/page_content/jobs")
        self.assertEqual(kwargs["headers"], {"X-Sync-Token": "sync-secret"})
        self.assertEqual(
            kwargs["json"],
            {
                "operations": [
                    {"component_id": 620, "action": "upsert"},
                    {"component_id": 621, "action": "upsert"},
                ],
                "actor_email": None,
                "session_id": None,
            },
        )

    async def test_large_batches_are_split(self) -> None:
        client = self._client()
        with mock.patch.dict(os.environ, self.CONFIGURED), mock.patch(
            "app.services.agent_index_queue.get_http_client", return_value=client
        ):
            self.assertTrue(await queue_component_reindex(range(1, 1202)))
        self.assertEqual(
            [len(call.kwargs["json"]["operations"]) for call in client.post.await_args_list],
            [500, 500, 201],
        )

    async def test_nothing_to_queue_or_not_configured_makes_no_call(self) -> None:
        client = self._client()
        with mock.patch("app.services.agent_index_queue.get_http_client", return_value=client):
            with mock.patch.dict(os.environ, self.CONFIGURED):
                self.assertFalse(await queue_component_reindex([]))
            with mock.patch.dict(os.environ, {"AGENT_API_URL": "", "AGENT_SYNC_TOKEN": ""}):
                self.assertFalse(await queue_component_reindex([620]))
        client.post.assert_not_awaited()

    async def test_a_failure_is_reported_never_raised(self) -> None:
        for client in (self._client(response=_Response(503)), self._client(error=OSError("down"))):
            with self.subTest(client=client), mock.patch.dict(os.environ, self.CONFIGURED), mock.patch(
                "app.services.agent_index_queue.get_http_client", return_value=client
            ), self.assertLogs("app.services.agent_index_queue", level="WARNING") as logs:
                self.assertFalse(await queue_component_reindex([620]))
            self.assertNotIn("sync-secret", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
