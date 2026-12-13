"""Phase 2W-2 of the 2-way sync: the Airtable writer on its own
(plan_airtable_two_way_sync §5.8, §5.9).

Airtable is never called: the writer gets a fake sink that records every
call, and the production sink is tested with its HTTP adapter patched.
"""

from __future__ import annotations

import json
import logging
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse

import requests
from requests.adapters import HTTPAdapter

from app.services.airtable_sync import airtable_writer as w
from app.services.airtable_sync.airtable_writer import (
    AirtableWriter,
    FieldInfo,
    Locator,
    PyairtableSink,
    TableRef,
    build_write_config,
    convert_value,
)
from app.services.airtable_sync.settings_service import AirtableSyncError

TOKEN = "patSECRETTOKEN1234.abcdefabcdef"
HUB = "appHUBBASE000000a"
FPT = "appFUNDPROGRAM00b"
REC1 = "recAAAAAAAAAAAAA1"
REC2 = "recBBBBBBBBBBBBB2"
REC3 = "recCCCCCCCCCCCCC3"
ROW1 = "recROWROWROWROW01"
ROW2 = "recROWROWROWROW02"

READ_SETTINGS = {
    "AIRTABLE_API_KEY": TOKEN,
    "RENPHIL_HUB_BASE_ID": HUB,
    "AIRTABLE_FUND_PROGRAM_BASE_ID": FPT,
    "AIRTABLE_SYNC_CLUSTERS_TABLE": "tblHubClusters000",
    "AIRTABLE_SYNC_CLUSTERS_NAME_FIELD": "Name",
    "AIRTABLE_SYNC_CLUSTERS_RECORD_ID_FIELD": "Record Id",
    "AIRTABLE_SYNC_PROGRAMS_TABLE": "tblHubPrograms000",
    "AIRTABLE_SYNC_PROGRAMS_NAME_FIELD": "Name",
    "AIRTABLE_SYNC_PROGRAMS_RECORD_ID_FIELD": "Record ID",
    "AIRTABLE_SYNC_PROGRAMS_CLUSTER_RECORD_ID_FIELD": "Cluster Record Id",
    "AIRTABLE_SYNC_PROGRAMS_CLUSTER_LINK_FIELD": "Program Cluster",
    "USERS_TABLE": "tblHubUsers000000",
    "AIRTABLE_SYNC_USERS_RECORD_ID_FIELD": "Record ID",
    "USERS_NAME_FIELD": "Name",
    "USERS_WORK_EMAIL_FIELD": "Work Email",
    "USERS_ALIAS_EMAIL_FIELD": "Alias Email",
    "USERS_STATUS_FIELD": "Status",
    "USERS_START_DATE_FIELD": "Start Date",
    "USERS_EMPLOYMENT_TYPE_FIELD": "Employment Type",
    "AIRTABLE_SYNC_USERS_POST_ON_WEBSITE_FIELD": "Post on Website",
    "AIRTABLE_SYNC_USERS_ADD_TO_WEBSITE_DATE_FIELD": "Add to Website Date",
    "AIRTABLE_SYNC_PROGRAM_ROLES_TABLE": "tblHubRoles000000",
    "AIRTABLE_SYNC_PROGRAM_ROLES_DESIGNATION_FIELD": "Designation",
    "AIRTABLE_SYNC_PROGRAM_ROLES_EMPLOYEE_RECORD_ID_FIELD": "Employee Record ID",
    "AIRTABLE_SYNC_PROGRAM_ROLES_PROGRAM_RECORD_ID_FIELD": "Original Program Record ID",
}
WRITE_SETTINGS = {
    "AIRTABLE_SYNC_WRITE_CLUSTERS_TABLE": "tblISsCcfN04d0Z0N",
    "AIRTABLE_SYNC_WRITE_PROGRAMS_TABLE": "tblj34ByiDh40US4x",
    "AIRTABLE_SYNC_WRITE_CLUSTERS_RECORD_ID_FIELD": "Record ID",
}


def make_settings(**overrides):
    return SimpleNamespace(**{**READ_SETTINGS, **WRITE_SETTINGS, **overrides})


def all_on(**overrides):
    return make_settings(
        AIRTABLE_SYNC_WRITE_SCOPES=True,
        AIRTABLE_SYNC_WRITE_USERS=True,
        AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=True,
        **overrides,
    )


def text(name):
    return FieldInfo(name, "singleLineText")


USERS_SCHEMA = {
    "Record ID": FieldInfo("Record ID", "formula"),
    "Name": FieldInfo("Name", "multilineText"),
    "Work Email": FieldInfo("Work Email", "email"),
    "Alias Email": FieldInfo("Alias Email", "email"),
    "Status": FieldInfo("Status", "singleSelect", choices=("Active", "Inactive")),
    "Start Date": FieldInfo("Start Date", "date"),
    "Employment Type": FieldInfo("Employment Type", "multipleSelects", choices=("Full-time", "Fellow", "Contractor")),
    "Post on Website": FieldInfo("Post on Website", "checkbox"),
    "Add to Website Date": FieldInfo("Add to Website Date", "dateTime"),
}
ROLES_SCHEMA = {
    "Employee Record ID": text("Employee Record ID"),
    "Original Program Record ID": text("Original Program Record ID"),
    "Designation": FieldInfo("Designation", "singleSelect", choices=("Program Lead", "Member", "Advisor")),
}
CLUSTERS_SCHEMA = {"Record ID": FieldInfo("Record ID", "formula"), "Name": text("Name")}
PROGRAMS_SCHEMA = {
    "Record ID": FieldInfo("Record ID", "formula"),
    "Name": text("Name"),
    "Cluster Record Id": text("Cluster Record Id"),
    "Bridge Field to Cluster Record Id": text("Bridge Field to Cluster Record Id"),
    "Program Cluster": FieldInfo("Program Cluster", "multipleRecordLinks", linked_table_id="tblISsCcfN04d0Z0N"),
}
HUB_PROGRAMS_SCHEMA = {
    "Record ID": text("Record ID"),
    "Program Cluster": FieldInfo("Program Cluster", "multipleRecordLinks", linked_table_id="tblHubClusters000"),
}
HUB_CLUSTERS_SCHEMA = {"Record Id": text("Record Id")}

SCHEMAS = {
    TableRef(HUB, "tblHubUsers000000"): USERS_SCHEMA,
    TableRef(HUB, "tblHubRoles000000"): ROLES_SCHEMA,
    TableRef(HUB, "tblISsCcfN04d0Z0N"): CLUSTERS_SCHEMA,
    TableRef(HUB, "tblj34ByiDh40US4x"): PROGRAMS_SCHEMA,
    TableRef(HUB, "tblHubPrograms000"): HUB_PROGRAMS_SCHEMA,
    TableRef(HUB, "tblHubClusters000"): HUB_CLUSTERS_SCHEMA,
}


class FakeSink:
    """Records every call. `find` answers from a per-table queue (default:
    no rows); it never evaluates the formula."""

    def __init__(self, schemas=None):
        self.schemas = dict(SCHEMAS if schemas is None else schemas)
        self.calls: list[tuple] = []
        self.found: dict[TableRef, list[list[dict]]] = {}
        self.fail: dict[str, Exception] = {}

    def answer(self, table: TableRef, *rows: dict):
        self.found.setdefault(table, []).append(list(rows))

    def _maybe_fail(self, op):
        if op in self.fail:
            raise self.fail[op]

    def find(self, table, formula):
        self.calls.append(("find", table, formula))
        self._maybe_fail("find")
        queue = self.found.get(table) or []
        return queue.pop(0) if queue else []

    def update(self, table, row_id, fields):
        self.calls.append(("update", table, row_id, fields))
        self._maybe_fail("update")
        return {"id": row_id, "fields": fields}

    def create(self, table, fields):
        self.calls.append(("create", table, fields))
        self._maybe_fail("create")
        return {"id": "recNEWNEWNEWNEW01", "fields": fields}

    def delete(self, table, row_id):
        self.calls.append(("delete", table, row_id))
        self._maybe_fail("delete")

    def field_schema(self, table):
        self.calls.append(("schema", table))
        self._maybe_fail("schema")
        return self.schemas[table]

    def ops(self):
        return [c[0] for c in self.calls]

    def writes(self):
        return [c for c in self.calls if c[0] in ("update", "create", "delete")]


def row(row_id, **fields):
    return {"id": row_id, "fields": fields}


def http_error(status, text=""):
    response = requests.Response()
    response.status_code = status
    response._content = text.encode()
    return requests.HTTPError(f"{status} Client Error: {text}", response=response)


class WriterTestBase(unittest.TestCase):
    def setUp(self):
        self.sink = FakeSink()

    def writer(self, settings=None):
        self.config = build_write_config(settings if settings is not None else all_on())
        return AirtableWriter(self.config, self.sink)


# ---------------------------------------------------------
# Conversion (§5.9)
# ---------------------------------------------------------


class ConvertTests(unittest.TestCase):
    def test_text_types_trim_and_clear(self):
        for kind in ("singleLineText", "multilineText", "email"):
            info = FieldInfo("F", kind)
            self.assertEqual(convert_value(info, "  Ada Lovelace "), "Ada Lovelace")
            self.assertIsNone(convert_value(info, "   "))
            self.assertIsNone(convert_value(info, None))

    def test_checkbox(self):
        info = FieldInfo("F", "checkbox")
        self.assertIs(convert_value(info, True), True)
        self.assertIs(convert_value(info, False), False)
        self.assertIs(convert_value(info, None), False)
        with self.assertRaises(AirtableSyncError) as ctx:
            convert_value(info, "yes")
        self.assertEqual(ctx.exception.code, w.INVALID_VALUE)

    def test_date(self):
        from datetime import date

        info = FieldInfo("F", "date")
        self.assertEqual(convert_value(info, date(2026, 1, 5)), "2026-01-05")
        self.assertEqual(convert_value(info, "2026-01-05T10:00:00Z"), "2026-01-05")
        self.assertIsNone(convert_value(info, None))
        self.assertIsNone(convert_value(info, ""))
        with self.assertRaises(AirtableSyncError) as ctx:
            convert_value(info, "next tuesday")
        self.assertEqual(ctx.exception.code, w.INVALID_VALUE)

    def test_datetime_is_iso_utc(self):
        from datetime import datetime, timedelta, timezone

        info = FieldInfo("F", "dateTime")
        aware = datetime(2026, 3, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(convert_value(info, aware), "2026-03-01T10:00:00Z")
        self.assertEqual(convert_value(info, datetime(2026, 3, 1, 12, 0)), "2026-03-01T12:00:00Z")
        self.assertEqual(convert_value(info, "2026-03-01T12:00:00Z"), "2026-03-01T12:00:00Z")
        self.assertIsNone(convert_value(info, None))
        with self.assertRaises(AirtableSyncError):
            convert_value(info, "soon")

    def test_single_select(self):
        info = FieldInfo("Designation", "singleSelect", choices=("Program Lead", "Member"))
        self.assertEqual(convert_value(info, "Member"), "Member")
        self.assertEqual(convert_value(info, " member "), "Member")  # Airtable's spelling is sent
        self.assertIsNone(convert_value(info, None))
        with self.assertRaises(AirtableSyncError) as ctx:
            convert_value(info, "Owner")
        self.assertEqual(ctx.exception.code, w.INVALID_OPTION)
        self.assertNotIn("—", ctx.exception.message)

    def test_multiple_select_splits_hub_text(self):
        info = FieldInfo("T", "multipleSelects", choices=("Full-time", "Fellow"))
        self.assertEqual(convert_value(info, "Full-time, Fellow"), ["Full-time", "Fellow"])
        self.assertEqual(convert_value(info, ["Fellow", "Fellow"]), ["Fellow"])
        self.assertEqual(convert_value(info, None), [])
        self.assertEqual(convert_value(info, ""), [])
        with self.assertRaises(AirtableSyncError) as ctx:
            convert_value(info, "Full-time, Intern")
        self.assertEqual(ctx.exception.code, w.INVALID_OPTION)

    def test_links_are_row_ids(self):
        info = FieldInfo("L", "multipleRecordLinks")
        self.assertEqual(convert_value(info, [REC1, REC2, REC1]), [REC1, REC2])
        self.assertEqual(convert_value(info, None), [])
        with self.assertRaises(AirtableSyncError) as ctx:
            convert_value(info, ["not-an-id"])
        self.assertEqual(ctx.exception.code, w.INVALID_VALUE)

    def test_computed_fields_are_not_writable(self):
        for kind in ("formula", "rollup", "multipleLookupValues", "createdTime", "autoNumber", "count"):
            with self.assertRaises(AirtableSyncError) as ctx:
                convert_value(FieldInfo("C", kind), "x")
            self.assertEqual(ctx.exception.code, w.FIELD_NOT_WRITABLE, kind)

    def test_unsupported_type_is_not_writable(self):
        with self.assertRaises(AirtableSyncError) as ctx:
            convert_value(FieldInfo("Headshot", "multipleAttachments"), [])
        self.assertEqual(ctx.exception.code, w.FIELD_NOT_WRITABLE)


class ConvertThroughWriterTests(WriterTestBase):
    def test_update_converts_by_live_type_and_clears(self):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblHubUsers000000"), row(ROW1, **{"Record ID": REC1, "Status": "Active"}))
        result = writer.update(
            self.config.users,
            Locator.record_id(REC1),
            {
                "status": "inactive",
                "start_date": "2026-02-03",
                "employment_type": "Fellow, Full-time",
                "post_on_website": True,
                "add_to_website_date": "2026-02-03T09:30:00+00:00",
                "work_email": "  ADA@renphil.org ",
                "name": "",
            },
        )
        sent = self.sink.writes()[0][3]
        self.assertEqual(sent, {
            "Status": "Inactive",
            "Start Date": "2026-02-03",
            "Employment Type": ["Fellow", "Full-time"],
            "Post on Website": True,
            "Add to Website Date": "2026-02-03T09:30:00Z",
            "Work Email": "ADA@renphil.org",
            "Name": None,  # cleared
        })
        self.assertEqual(dict(result.sent), sent)
        self.assertEqual(result.before["Status"], "Active")

    def test_invalid_option_writes_nothing(self):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblHubRoles000000"), row(ROW1))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.program_roles, Locator.pair(REC1, REC2), {"designation": "Studio Boss"})
        self.assertEqual(ctx.exception.code, w.INVALID_OPTION)
        self.assertEqual(self.sink.writes(), [])

    def test_computed_field_refused(self):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblHubUsers000000"), row(ROW1))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.users, Locator.record_id(REC1), {"record_id": REC2})
        self.assertEqual(ctx.exception.code, w.FIELD_NOT_WRITABLE)
        self.assertEqual(self.sink.writes(), [])

    def test_field_missing_from_table_is_named(self):
        writer = self.writer(all_on(USERS_POSITION_FIELD="Job Title"))
        self.sink.answer(TableRef(HUB, "tblHubUsers000000"), row(ROW1))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.users, Locator.record_id(REC1), {"position": "Lead"})
        self.assertEqual(ctx.exception.code, w.AIRTABLE_FIELD_MISSING)
        self.assertIn("Job Title", ctx.exception.message)
        self.assertIn("USERS_POSITION_FIELD", ctx.exception.message)
        self.assertEqual(self.sink.writes(), [])

    def test_unconfigured_field_names_its_setting(self):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblHubUsers000000"), row(ROW1))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.users, Locator.record_id(REC1), {"bio": "Hi"})
        self.assertEqual(ctx.exception.code, w.WRITEBACK_NOT_CONFIGURED)
        self.assertIn("USERS_BIO_FIELD", ctx.exception.message)

    def test_schema_read_once_per_writer(self):
        writer = self.writer()
        users = TableRef(HUB, "tblHubUsers000000")
        self.sink.answer(users, row(ROW1))
        self.sink.answer(users, row(ROW1))
        writer.update(self.config.users, Locator.record_id(REC1), {"status": "Active"})
        writer.update(self.config.users, Locator.record_id(REC1), {"name": "Ada"})
        self.assertEqual(self.sink.ops().count("schema"), 1)
        AirtableWriter(self.config, self.sink).schema(self.config.users)
        self.assertEqual(self.sink.ops().count("schema"), 2)

    def test_table_not_in_base_is_not_configured(self):
        self.sink.schemas = {}
        writer = self.writer()
        self.sink.field_schema = lambda table: (_ for _ in ()).throw(KeyError(table.table_id))
        self.sink.answer(TableRef(HUB, "tblHubUsers000000"), row(ROW1))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.users, Locator.record_id(REC1), {"name": "Ada"})
        self.assertEqual(ctx.exception.code, w.WRITEBACK_NOT_CONFIGURED)
        self.assertIn("USERS_TABLE", ctx.exception.message)


# ---------------------------------------------------------
# Locating (always a filtered list call)
# ---------------------------------------------------------


class LocateTests(WriterTestBase):
    def test_record_id_locate_is_filtered_list_on_right_table(self):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblISsCcfN04d0Z0N"), row(ROW1, Name="Old", **{"Record ID": REC1}))
        found = writer.locate(self.config.clusters, Locator.record_id(REC1))
        self.assertEqual(found.row_id, ROW1)
        self.assertEqual(found.value(self.config.clusters, "name"), "Old")
        self.assertEqual(self.sink.calls, [("find", TableRef(HUB, "tblISsCcfN04d0Z0N"), f"{{Record ID}} = '{REC1}'")])

    def test_every_operation_locates_with_find_never_by_id(self):
        writer = self.writer()
        roles = TableRef(HUB, "tblHubRoles000000")
        self.sink.answer(roles, row(ROW1))
        writer.update(self.config.program_roles, Locator.pair(REC1, REC2), {"designation": "Member"})
        self.sink.answer(roles, row(ROW1))
        writer.delete(self.config.program_roles, Locator.pair(REC1, REC2))
        writer.create(self.config.program_roles, {"designation": "Member"}, absent=Locator.pair(REC1, REC3))
        finds = [c for c in self.sink.calls if c[0] == "find"]
        self.assertEqual(len(finds), 3)
        self.assertTrue(all(c[1] == roles for c in finds))
        self.assertEqual(
            finds[0][2],
            f"AND({{Employee Record ID}} = '{REC1}', {{Original Program Record ID}} = '{REC2}')",
        )
        self.assertFalse(hasattr(self.sink, "get"))
        self.assertFalse(hasattr(w.AirtableSink, "get"))

    def test_bad_record_id_refused_before_any_call(self):
        writer = self.writer()
        for bad in ("rec123", "recAAAAAAAAAAAAA1' OR TRUE()", "tblAAAAAAAAAAAAA1", "", None):
            with self.assertRaises(AirtableSyncError) as ctx:
                writer.update(self.config.clusters, Locator.record_id(bad), {"name": "x"})
            self.assertEqual(ctx.exception.code, w.INVALID_VALUE)
        with self.assertRaises(AirtableSyncError):
            Locator.pair(REC1, "recSHORT")
        self.assertEqual(self.sink.calls, [])

    def test_quote_and_backslash_are_escaped(self):
        writer = self.writer()
        writer.find(self.config.clusters, Locator.name("O'Brien \\ Co"))
        formula = self.sink.calls[0][2]
        self.assertEqual(formula, "LOWER(TRIM({Name} & '')) = 'o\\'brien \\\\ co'")
        self.assertEqual(w.formula_string("a'b\\c"), "'a\\'b\\\\c'")

    def test_users_email_locator(self):
        writer = self.writer()
        writer.find(self.config.users, Locator.email("  Ada@RenPhil.org "))
        self.assertEqual(
            self.sink.calls[0],
            (
                "find",
                TableRef(HUB, "tblHubUsers000000"),
                "OR(LOWER(TRIM({Work Email} & '')) = 'ada@renphil.org', "
                "LOWER(TRIM({Alias Email} & '')) = 'ada@renphil.org')",
            ),
        )

    def test_zero_and_two_matches_for_update_and_delete(self):
        writer = self.writer()
        clusters = TableRef(HUB, "tblISsCcfN04d0Z0N")
        roles = TableRef(HUB, "tblHubRoles000000")
        # 2W-7 (D30): rows are deleted in the Program Roles copy only.
        for op in ("update", "delete"):
            call = (lambda: writer.update(self.config.clusters, Locator.record_id(REC1), {"name": "x"})) \
                if op == "update" else (lambda: writer.delete(self.config.program_roles, Locator.pair(REC1, REC2)))
            with self.assertRaises(AirtableSyncError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, w.AIRTABLE_RECORD_NOT_FOUND)
            self.sink.answer(clusters if op == "update" else roles, row(ROW1), row(ROW2))
            with self.assertRaises(AirtableSyncError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, w.AIRTABLE_RECORD_AMBIGUOUS)
            self.assertEqual(ctx.exception.details["row_ids"], [ROW1, ROW2])
        self.assertEqual(self.sink.writes(), [])

    def test_existing_row_refuses_create(self):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblISsCcfN04d0Z0N"), row(ROW1, Name="AI for Math"))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.create(self.config.clusters, {"name": "AI for Math"}, absent=Locator.name("AI for Math"))
        self.assertEqual(ctx.exception.code, w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.writes(), [])

    def test_create_checks_every_locator(self):
        writer = self.writer()
        users = TableRef(HUB, "tblHubUsers000000")
        self.sink.answer(users)  # no row with that name
        self.sink.answer(users, row(ROW1))  # but the email is taken
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.create(
                self.config.users, {"name": "Ada", "work_email": "ada@renphil.org"},
                absent=[Locator.name("Ada"), Locator.email("ada@renphil.org")],
            )
        self.assertEqual(ctx.exception.code, w.AIRTABLE_RECORD_EXISTS)
        self.assertEqual(self.sink.ops(), ["find", "find"])

    def test_create_returns_new_row_id(self):
        writer = self.writer()
        result = writer.create(
            self.config.programs, {"name": " New Program "}, absent=Locator.name("New Program"),
            extra_fields={"Name": "New Program"},
        )
        self.assertTrue(result.written)
        self.assertEqual(result.row_id, "recNEWNEWNEWNEW01")
        self.assertIsNone(result.before)
        self.assertEqual(self.sink.writes(), [("create", TableRef(HUB, "tblj34ByiDh40US4x"), {"Name": "New Program"})])


# ---------------------------------------------------------
# The switches
# ---------------------------------------------------------


class SwitchTests(WriterTestBase):
    def test_off_by_default(self):
        self.assertEqual(w.write_modes(make_settings()), {
            "scopes": "simulated", "users": "simulated", "program_roles": "simulated",
        })
        config = build_write_config(make_settings())
        self.assertFalse(any(t.live for t in config.targets()))

    def test_modes_from_switches(self):
        self.assertEqual(
            w.write_modes(make_settings(AIRTABLE_SYNC_WRITE_USERS=True, AIRTABLE_SYNC_WRITE_SCOPES="true")),
            {"scopes": "live", "users": "live", "program_roles": "simulated"},
        )

    def test_switch_off_simulates_every_operation_but_still_reads(self):
        writer = self.writer(make_settings())
        clusters = TableRef(HUB, "tblISsCcfN04d0Z0N")
        roles = TableRef(HUB, "tblHubRoles000000")
        self.sink.answer(clusters, row(ROW1, Name="Old"))
        update = writer.update(self.config.clusters, Locator.record_id(REC1), {"name": "New"})
        create = writer.create(self.config.clusters, {"name": "Other"}, absent=Locator.name("Other"))
        self.sink.answer(roles, row(ROW1, Designation="Member"))
        delete = writer.delete(self.config.program_roles, Locator.pair(REC1, REC2))
        for result in (update, create, delete):
            self.assertTrue(result.simulated)
            self.assertFalse(result.written)
        self.assertEqual(update.row_id, ROW1)
        self.assertEqual(dict(update.before), {"Name": "Old"})
        self.assertEqual(dict(update.sent), {"Name": "New"})
        self.assertIsNone(create.row_id)
        self.assertEqual(dict(create.sent), {"Name": "Other"})
        self.assertEqual(delete.before["Designation"], "Member")
        self.assertEqual(self.sink.writes(), [])
        self.assertIn("find", self.sink.ops())
        self.assertIn("schema", self.sink.ops())

    def test_switch_off_still_validates(self):
        writer = self.writer(make_settings())
        self.sink.answer(TableRef(HUB, "tblHubRoles000000"), row(ROW1))
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.program_roles, Locator.pair(REC1, REC2), {"designation": "Nope"})
        self.assertEqual(ctx.exception.code, w.INVALID_OPTION)

    def test_one_switch_on_others_off(self):
        writer = self.writer(make_settings(AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=True))
        roles = TableRef(HUB, "tblHubRoles000000")
        users = TableRef(HUB, "tblHubUsers000000")
        self.sink.answer(roles, row(ROW1))
        self.sink.answer(users, row(ROW2))
        self.sink.answer(TableRef(HUB, "tblISsCcfN04d0Z0N"), row(ROW2))
        roles_result = writer.update(self.config.program_roles, Locator.pair(REC1, REC2), {"designation": "Advisor"})
        users_result = writer.update(self.config.users, Locator.record_id(REC1), {"name": "Ada"})
        scopes_result = writer.update(self.config.clusters, Locator.record_id(REC1), {"name": "X"})
        self.assertTrue(roles_result.written)
        self.assertTrue(users_result.simulated)
        self.assertTrue(scopes_result.simulated)
        self.assertEqual(self.sink.writes(), [("update", roles, ROW1, {"Designation": "Advisor"})])


# ---------------------------------------------------------
# Targets from settings
# ---------------------------------------------------------


class TargetConfigTests(unittest.TestCase):
    def test_users_and_program_roles_fall_back_to_read_tables(self):
        config = build_write_config(make_settings())
        self.assertEqual(config.users.ref, TableRef(HUB, "tblHubUsers000000"))
        self.assertEqual(config.users.fields["record_id"], "Record ID")
        self.assertEqual(config.users.fields["work_email"], "Work Email")
        self.assertEqual(config.program_roles.ref, TableRef(HUB, "tblHubRoles000000"))
        self.assertEqual(config.program_roles.fields["designation"], "Designation")

    def test_users_and_program_roles_overrides(self):
        config = build_write_config(make_settings(
            AIRTABLE_SYNC_WRITE_USERS_BASE="appSOURCEUSERS0001",
            AIRTABLE_SYNC_WRITE_USERS_TABLE="tblSourceUsers001",
            AIRTABLE_SYNC_WRITE_USERS_FIELD_NAMES="status=Employee Status; record_id = RID",
            AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_TABLE="tblSourceRoles001",
            AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_DESIGNATION_FIELD="Role",
        ))
        self.assertEqual(config.users.ref, TableRef("appSOURCEUSERS0001", "tblSourceUsers001"))
        self.assertEqual(config.users.fields["status"], "Employee Status")
        self.assertEqual(config.users.fields["record_id"], "RID")
        self.assertEqual(config.users.fields["name"], "Name")
        self.assertEqual(config.program_roles.ref, TableRef(HUB, "tblSourceRoles001"))
        self.assertEqual(config.program_roles.fields["designation"], "Role")
        self.assertEqual(config.program_roles.fields["employee_record_id"], "Employee Record ID")

    def test_bad_users_override_makes_target_unconfigured(self):
        config = build_write_config(make_settings(AIRTABLE_SYNC_WRITE_USERS_FIELD_NAMES="nonsense=X"))
        with self.assertRaises(AirtableSyncError) as ctx:
            config.users.ref
        self.assertEqual(ctx.exception.code, w.WRITEBACK_NOT_CONFIGURED)
        self.assertIn("AIRTABLE_SYNC_WRITE_USERS_FIELD_NAMES", ctx.exception.message)

    def test_scopes_targets(self):
        config = build_write_config(make_settings())
        # The table overrides (a test base's tables); the base is the copies'.
        self.assertEqual(config.clusters.ref, TableRef(HUB, "tblISsCcfN04d0Z0N"))
        self.assertEqual(config.clusters.fields["record_id"], "Record ID")  # write override
        self.assertEqual(config.clusters.fields["name"], "Name")  # read fallback
        self.assertEqual(config.programs.ref, TableRef(HUB, "tblj34ByiDh40US4x"))
        # 2W-6: the bridge (default name) and the read-side "Cluster Record
        # Id" (read fallback); no link field, no local targets.
        self.assertEqual(config.programs.fields["cluster_bridge"], "Bridge Field to Cluster Record Id")
        self.assertEqual(config.programs.fields["cluster_record_ids"], "Cluster Record Id")
        self.assertNotIn("cluster_link", config.programs.fields)
        self.assertEqual([t.name for t in config.targets()], ["clusters", "programs", "users", "program_roles"])

    def test_scope_targets_default_to_the_copies_the_sync_reads(self):
        # 2W-4 (2-way plan §5.8, D3): no write override → the RenPhil Hub
        # base and the copies' tables and fields; the Fund & Program Tracker
        # base is never used, even when it is set.
        config = build_write_config(SimpleNamespace(**READ_SETTINGS))
        self.assertEqual(config.clusters.ref, TableRef(HUB, "tblHubClusters000"))
        self.assertEqual(config.clusters.fields["record_id"], "Record Id")
        self.assertEqual(config.clusters.fields["name"], "Name")
        self.assertEqual(config.programs.ref, TableRef(HUB, "tblHubPrograms000"))
        self.assertEqual(config.programs.fields["record_id"], "Record ID")
        self.assertEqual(config.programs.fields["name"], "Name")
        for target in config.targets():
            self.assertNotEqual(target.base_id, FPT, target.name)

    def test_scope_targets_without_the_hub_base_are_not_configured(self):
        settings = SimpleNamespace(**{k: v for k, v in READ_SETTINGS.items() if k != "RENPHIL_HUB_BASE_ID"})
        config = build_write_config(settings)
        for target in (config.clusters, config.programs):
            with self.assertRaises(AirtableSyncError) as ctx:
                target.ref
            self.assertIn("AIRTABLE_SYNC_WRITE_", ctx.exception.message)
            self.assertNotIn("FUND_PROGRAM", ctx.exception.message)

    def test_unconfigured_scopes_target(self):
        settings = make_settings(AIRTABLE_SYNC_WRITE_SCOPES=True)
        del settings.AIRTABLE_SYNC_WRITE_CLUSTERS_TABLE
        settings.AIRTABLE_SYNC_CLUSTERS_TABLE = None
        settings.AIRTABLE_SYNC_PROGRAMS_CLUSTER_RECORD_ID_FIELD = None
        config = build_write_config(settings)
        sink = FakeSink()
        writer = AirtableWriter(config, sink)
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(config.clusters, Locator.record_id(REC1), {"name": "x"})
        self.assertEqual(ctx.exception.code, w.WRITEBACK_NOT_CONFIGURED)
        self.assertIn("AIRTABLE_SYNC_WRITE_CLUSTERS_TABLE", ctx.exception.message)
        self.assertTrue(w.is_general_failure(ctx.exception))
        # "Cluster Record Id" unset on both settings: requiring it names the
        # write setting, before any call.
        with self.assertRaises(AirtableSyncError) as ctx:
            config.programs.require("record_id", "cluster_record_ids")
        self.assertIn("AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_RECORD_ID_FIELD", ctx.exception.message)
        self.assertEqual(sink.writes(), [])
        # The other targets still work.
        self.assertTrue(config.users.configured)

    def test_scope_base_override(self):
        config = build_write_config(make_settings(AIRTABLE_SYNC_WRITE_CLUSTERS_BASE="appOTHERBASE00001"))
        self.assertEqual(config.clusters.base_id, "appOTHERBASE00001")
        self.assertEqual(config.programs.base_id, HUB)

    def test_token_fallback_and_repr(self):
        self.assertEqual(build_write_config(make_settings()).api_key, TOKEN)
        config = build_write_config(make_settings(AIRTABLE_SYNC_WRITE_API_KEY="patWRITE.x"))
        self.assertEqual(config.api_key, "patWRITE.x")
        self.assertNotIn("patWRITE.x", repr(config))
        no_token = build_write_config(make_settings(AIRTABLE_API_KEY=None))
        with self.assertRaises(AirtableSyncError) as ctx:
            AirtableWriter(no_token).sink
        self.assertEqual(ctx.exception.code, w.WRITEBACK_NOT_CONFIGURED)


# ---------------------------------------------------------
# Link cells
# ---------------------------------------------------------


BRIDGE = "Bridge Field to Cluster Record Id"


class BridgeTests(WriterTestBase):
    """2W-6 (§5.8 "The bridge"): `set_id_list` writes one text cell."""

    def setUp(self):
        super().setUp()
        self.writer_ = self.writer()
        self.programs = TableRef(HUB, "tblj34ByiDh40US4x")

    def _set(self, ids, current=None, writer=None):
        fields = {BRIDGE: current} if current is not None else {}
        self.sink.answer(self.programs, row(ROW1, **fields))
        return (writer or self.writer_).set_id_list(self.config.programs, Locator.record_id(REC1), "cluster_bridge", ids)

    def test_ids_joined_in_one_text_update(self):
        result = self._set([REC2, REC3, REC2])
        self.assertTrue(result.written)
        self.assertEqual(result.operation, "set_id_list")
        self.assertEqual(self.sink.writes(), [("update", self.programs, ROW1, {BRIDGE: f"{REC2},{REC3}"})])
        finds = [c for c in self.sink.calls if c[0] == "find"]
        self.assertEqual(finds, [("find", self.programs, f"{{Record ID}} = '{REC1}'")])

    def test_every_id_checked_before_any_call(self):
        with self.assertRaises(AirtableSyncError) as ctx:
            self.writer_.set_id_list(self.config.programs, Locator.record_id(REC1), "cluster_bridge", [REC2, "recSHORT"])
        self.assertEqual(ctx.exception.code, w.INVALID_VALUE)
        self.assertEqual(self.sink.calls, [])

    def test_same_text_is_unchanged(self):
        self.assertEqual(self._set([REC2, REC3], current=f"{REC2},{REC3}").status, w.UNCHANGED)
        self.assertEqual(self._set([], current="none").status, w.UNCHANGED)
        self.assertEqual(self.sink.writes(), [])
        # Different order is a different list: written.
        self.assertTrue(self._set([REC3, REC2], current=f"{REC2},{REC3}").written)

    def test_empty_list_writes_the_clear_word_never_an_empty_cell(self):
        # D27: an empty bridge does nothing; the last cluster is cleared
        # with the clear word (default "none").
        self.assertTrue(self._set([], current=None).written)
        self.assertTrue(self._set([], current=REC2).written)
        self.assertEqual(
            self.sink.writes(),
            [("update", self.programs, ROW1, {BRIDGE: "none"}), ("update", self.programs, ROW1, {BRIDGE: "none"})],
        )
        writer = self.writer(all_on(AIRTABLE_SYNC_WRITE_BRIDGE_CLEAR_VALUE=" null "))
        self._set([], writer=writer)
        self.assertEqual(self.sink.writes()[-1][3], {BRIDGE: "null"})
        self.assertEqual(w.bridge_clear_value(make_settings(AIRTABLE_SYNC_WRITE_BRIDGE_CLEAR_VALUE="")), "none")

    def test_separator_setting_kept_untrimmed(self):
        writer = self.writer(all_on(AIRTABLE_SYNC_WRITE_BRIDGE_SEPARATOR=", "))
        self._set([REC2, REC3], writer=writer)
        self.assertEqual(self.sink.writes()[-1][3], {BRIDGE: f"{REC2}, {REC3}"})
        self.assertEqual(w.bridge_separator(make_settings(AIRTABLE_SYNC_WRITE_BRIDGE_SEPARATOR="  ")), ",")

    def test_bridge_name_setting(self):
        config = build_write_config(make_settings(AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_BRIDGE_FIELD="My Bridge"))
        self.assertEqual(config.programs.fields["cluster_bridge"], "My Bridge")
        self.assertEqual(config.programs.field_settings["cluster_bridge"], w.CLUSTER_BRIDGE_SETTING)

    def test_non_text_field_not_writable(self):
        for name, info in (
            ("link", FieldInfo(BRIDGE, "multipleRecordLinks")),
            ("lookup", FieldInfo(BRIDGE, "multipleLookupValues")),
            ("email", FieldInfo(BRIDGE, "email")),
        ):
            self.sink.schemas[self.programs] = {**PROGRAMS_SCHEMA, BRIDGE: info}
            writer = self.writer()
            with self.assertRaises(AirtableSyncError, msg=name) as ctx:
                self._set([REC2], writer=writer)
            self.assertEqual(ctx.exception.code, w.FIELD_NOT_WRITABLE)
        self.assertEqual(self.sink.writes(), [])

    def test_switch_off_simulates(self):
        result = self._set([REC2], writer=self.writer(make_settings()))
        self.assertTrue(result.simulated)
        self.assertEqual(dict(result.sent), {BRIDGE: REC2})
        self.assertEqual(self.sink.writes(), [])

    def test_no_link_write_path_left(self):
        self.assertFalse(hasattr(AirtableWriter, "change_link"))
        config = build_write_config(make_settings())
        self.assertFalse(hasattr(config, "programs_local"))
        self.assertFalse(hasattr(config, "clusters_local"))


# ---------------------------------------------------------
# Errors, the token, general failures
# ---------------------------------------------------------


class ErrorTests(WriterTestBase):
    def _failing_update(self, exc):
        writer = self.writer()
        self.sink.answer(TableRef(HUB, "tblISsCcfN04d0Z0N"), row(ROW1))
        self.sink.fail["update"] = exc
        with self.assertRaises(AirtableSyncError) as ctx:
            writer.update(self.config.clusters, Locator.record_id(REC1), {"name": "x"})
        return ctx.exception

    def test_http_error_codes(self):
        for status, code in ((401, w.AIRTABLE_TOKEN_REFUSED), (403, w.AIRTABLE_TOKEN_REFUSED),
                             (422, w.AIRTABLE_WRITE_FAILED), (503, w.AIRTABLE_WRITE_FAILED)):
            with self.subTest(status=status):
                self.sink = FakeSink()
                with self.assertLogs(w.logger, level="WARNING"):
                    err = self._failing_update(http_error(status))
                self.assertEqual(err.code, code)
                self.assertEqual(err.details["status"], status)
                self.assertIn(str(status), err.message)

    def test_unreachable(self):
        with self.assertLogs(w.logger, level="WARNING"):
            err = self._failing_update(requests.ConnectionError("boom"))
        self.assertEqual(err.code, w.AIRTABLE_UNREACHABLE)

    def test_token_never_in_message_or_log(self):
        for exc in (
            http_error(401, f"bad token {TOKEN}"),
            http_error(422, f"echo {TOKEN}"),
            requests.ConnectionError(f"https://x/?key={TOKEN}"),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.sink = FakeSink()
                with self.assertLogs(w.logger, level="DEBUG") as logs:
                    err = self._failing_update(exc)
                self.assertNotIn(TOKEN, err.message)
                self.assertNotIn(TOKEN, str(err))
                self.assertNotIn(TOKEN, repr(err.details))
                for record in logs.records:
                    self.assertNotIn(TOKEN, record.getMessage())

    def test_no_em_dash_in_messages(self):
        with self.assertLogs(w.logger, level="WARNING"):
            err = self._failing_update(http_error(500))
        self.assertNotIn("—", err.message)

    def test_general_failure_predicate(self):
        self.assertEqual(
            w.GENERAL_FAILURE_CODES,
            {w.AIRTABLE_TOKEN_REFUSED, w.AIRTABLE_UNREACHABLE, w.WRITEBACK_NOT_CONFIGURED},
        )
        for code in w.GENERAL_FAILURE_CODES:
            self.assertTrue(w.is_general_failure(AirtableSyncError(code, "m")))
        for code in (w.AIRTABLE_WRITE_FAILED, w.AIRTABLE_RECORD_NOT_FOUND, w.AIRTABLE_RECORD_AMBIGUOUS,
                     w.AIRTABLE_RECORD_EXISTS, w.FIELD_NOT_WRITABLE, w.INVALID_OPTION,
                     w.AIRTABLE_FIELD_MISSING, w.INVALID_VALUE):
            self.assertFalse(w.is_general_failure(AirtableSyncError(code, "m")))
        self.assertFalse(w.is_general_failure(ValueError("x")))


# ---------------------------------------------------------
# The production sink, without the network
# ---------------------------------------------------------


def _response(request, status=200, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body if body is not None else {}).encode()
    response.headers["Content-Type"] = "application/json"
    response.request = request
    response.url = request.url
    return response


class ProductionSinkTests(unittest.TestCase):
    def setUp(self):
        self.sent: list[tuple] = []
        self.replies: list[tuple[int, dict]] = []

        def fake_send(adapter, request, **kwargs):
            self.sent.append((adapter, request, kwargs))
            status, body = self.replies.pop(0) if self.replies else (200, {})
            return _response(request, status, body)

        patcher = mock.patch.object(HTTPAdapter, "send", autospec=True, side_effect=fake_send)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sink = PyairtableSink(TOKEN)
        self.table = TableRef(FPT, "tblISsCcfN04d0Z0N")

    def _body(self, request):
        return json.loads(request.body) if request.body else None

    def test_find_is_a_filtered_list_call(self):
        self.replies.append((200, {"records": [{"id": ROW1, "createdTime": "2026-01-01T00:00:00.000Z",
                                                "fields": {"Name": "A"}}]}))
        rows = self.sink.find(self.table, f"{{Record ID}} = '{REC1}'")
        self.assertEqual(rows[0]["id"], ROW1)
        _, request, kwargs = self.sent[0]
        self.assertEqual(request.method, "GET")
        url = urlparse(request.url)
        self.assertEqual(url.path, f"/v0/{FPT}/tblISsCcfN04d0Z0N")  # the table, never a record path
        query = parse_qs(url.query)
        self.assertEqual(query["filterByFormula"], [f"{{Record ID}} = '{REC1}'"])
        self.assertEqual(query["maxRecords"], ["10"])
        self.assertEqual(kwargs["timeout"], w.WRITE_REQUEST_TIMEOUT)
        self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")

    def test_update_create_delete_never_send_typecast(self):
        self.replies += [(200, {"id": ROW1, "fields": {}}), (200, {"id": ROW2, "fields": {}}),
                         (200, {"id": ROW1, "deleted": True})]
        self.sink.update(self.table, ROW1, {"Name": "New"})
        created = self.sink.create(self.table, {"Name": "Other"})
        self.sink.delete(self.table, ROW1)
        self.assertEqual(created["id"], ROW2)
        methods = [r.method for _, r, _ in self.sent]
        self.assertEqual(methods, ["PATCH", "POST", "DELETE"])
        self.assertEqual(self._body(self.sent[0][1]), {"fields": {"Name": "New"}})
        self.assertEqual(self._body(self.sent[1][1]), {"fields": {"Name": "Other"}})
        for _, request, kwargs in self.sent:
            self.assertNotIn(b"typecast", request.body or b"")
            self.assertEqual(kwargs["timeout"], w.WRITE_REQUEST_TIMEOUT)
        self.assertTrue(urlparse(self.sent[0][1].url).path.endswith(f"/tblISsCcfN04d0Z0N/{ROW1}"))
        self.assertTrue(urlparse(self.sent[1][1].url).path.endswith("/tblISsCcfN04d0Z0N"))

    def test_create_uses_the_no_5xx_retry_session(self):
        self.replies.append((200, {"id": ROW2, "fields": {}}))
        self.sink.create(self.table, {"Name": "x"})
        create_adapter = self.sent[0][0]
        self.assertIs(create_adapter.max_retries, w.CREATE_RETRY)
        self.replies.append((200, {"id": ROW1, "fields": {}}))
        self.sink.update(self.table, ROW1, {"Name": "x"})
        self.assertIs(self.sent[1][0].max_retries, w.SAFE_RETRY)

    def test_schema(self):
        self.replies.append((200, {"tables": [{
            "id": "tblISsCcfN04d0Z0N", "name": "Cluster", "primaryFieldId": "fld00000000000001",
            "fields": [
                {"id": "fld00000000000001", "name": "Name", "type": "singleLineText"},
                {"id": "fld00000000000002", "name": "Record ID", "type": "formula",
                 "options": {"isValid": True, "formula": "RECORD_ID()", "referencedFieldIds": [],
                             "result": {"type": "singleLineText"}}},
                {"id": "fld00000000000003", "name": "Kind", "type": "singleSelect",
                 "options": {"choices": [{"id": "sel00000000000001", "name": "A", "color": "blueLight2"},
                                         {"id": "sel00000000000002", "name": "B"}]}},
                {"id": "fld00000000000004", "name": "Programs", "type": "multipleRecordLinks",
                 "options": {"linkedTableId": "tblj34ByiDh40US4x", "isReversed": False,
                             "prefersSingleRecordLink": False}},
            ],
            "views": [{"id": "viw00000000000001", "name": "Grid view", "type": "grid"}],
        }]}))
        schema = self.sink.field_schema(self.table)
        self.assertEqual(schema["Name"].type, "singleLineText")
        self.assertEqual(schema["Record ID"].type, "formula")
        self.assertEqual(schema["Kind"].choices, ("A", "B"))
        self.assertEqual(schema["Programs"].linked_table_id, "tblj34ByiDh40US4x")
        self.assertEqual(self.sent[0][1].method, "GET")
        self.assertTrue(urlparse(self.sent[0][1].url).path.endswith(f"/meta/bases/{FPT}/tables"))
        with self.assertRaises(KeyError):
            self.replies.append((200, {"tables": []}))
            self.sink.field_schema(TableRef(FPT, "tblMISSINGMISSING"))

    def test_http_error_through_writer_scrubs_token(self):
        config = build_write_config(all_on())
        writer = AirtableWriter(config, self.sink)
        self.replies.append((401, {"error": {"type": "AUTHENTICATION_REQUIRED", "message": f"x {TOKEN}"}}))
        with self.assertLogs(w.logger, level="WARNING") as logs:
            with self.assertRaises(AirtableSyncError) as ctx:
                writer.find(config.clusters, Locator.record_id(REC1))
        self.assertEqual(ctx.exception.code, w.AIRTABLE_TOKEN_REFUSED)
        self.assertNotIn(TOKEN, ctx.exception.message)
        for record in logs.records:
            self.assertNotIn(TOKEN, record.getMessage())


class RetryRuleTests(unittest.TestCase):
    def test_429_retried_for_every_call(self):
        for method in ("GET", "POST", "PATCH", "DELETE"):
            self.assertTrue(w.SAFE_RETRY.is_retry(method, 429), method)
            self.assertTrue(w.CREATE_RETRY.is_retry(method, 429), method)

    def test_5xx_retried_only_when_safe(self):
        for status in (500, 502, 503, 504):
            for method in ("GET", "PATCH", "DELETE", "POST"):  # POST here = a long find (listRecords)
                self.assertTrue(w.SAFE_RETRY.is_retry(method, status), (method, status))
            self.assertFalse(w.CREATE_RETRY.is_retry("POST", status), status)

    def test_create_never_retries_a_read_error(self):
        self.assertEqual(w.CREATE_RETRY.read, 0)

    def test_final_status_is_returned_not_raised_as_retry_error(self):
        self.assertFalse(w.SAFE_RETRY.raise_on_status)
        self.assertFalse(w.CREATE_RETRY.raise_on_status)

    def test_timeouts_shorter_than_the_reader(self):
        from app.services.airtable_sync import airtable_reader

        self.assertEqual(w.WRITE_REQUEST_TIMEOUT, (5, 20))
        self.assertLess(w.WRITE_REQUEST_TIMEOUT[1], airtable_reader._REQUEST_TIMEOUT[1])


class ModuleBoundaryTests(unittest.TestCase):
    def test_reader_has_no_write_path(self):
        from app.services.airtable_sync import airtable_reader

        self.assertFalse(hasattr(airtable_reader.PyairtableSource, "update"))
        self.assertFalse(hasattr(airtable_reader.PyairtableSource, "create"))

    def test_middleware_source_has_no_write_path(self):
        from app.services.airtable_sync import middleware_source

        for cls in (middleware_source.MiddlewareClient, middleware_source.MiddlewareSource):
            for name in ("post", "patch", "delete", "create", "update"):
                self.assertFalse(hasattr(cls, name), f"{cls.__name__}.{name}")

    def test_only_the_sink_writes_to_the_middleware(self):
        """In the sync package, a module can send a POST, PATCH, PUT or
        DELETE only if it imports an HTTP library and calls a write verb (or
        `.request(`) on something. Exactly two do: middleware_sink.py (the
        middleware) and airtable_writer.py (pyairtable, straight to Airtable:
        the known exception, which knows nothing of the middleware)."""
        import pathlib
        import re

        from app.services.airtable_sync import middleware_sink

        http_import = re.compile(
            r"^\s*(import (requests|httpx|aiohttp|urllib3|http\.client)|from (requests|httpx|aiohttp|urllib3|urllib\.request|http\.client)\b"
            r"|import urllib\.request)",
            re.MULTILINE,
        )
        write_call = re.compile(r"\.(post|patch|put|delete|request)\(")
        folder = pathlib.Path(middleware_sink.__file__).parent
        writers = set()
        for path in folder.rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if http_import.search(source) and write_call.search(source):
                writers.add(path.name)
        self.assertEqual(writers, {"middleware_sink.py", "airtable_writer.py"})

        direct = (folder / "airtable_writer.py").read_text(encoding="utf-8")
        for word in ("AIRTABLE_MIDDLEWARE_URL", "AIRTABLE_MIDDLEWARE_API_KEY", "MIDDLEWARE_PATHS", "X-API-Key"):
            self.assertNotIn(word, direct)
        reader = (folder / "middleware_source.py").read_text(encoding="utf-8")
        self.assertIsNone(write_call.search(reader))
        self.assertIsNone(re.search(r"\b(POST|PATCH|DELETE)\b", reader.split('"""', 2)[2]))

        # Nothing in the app reaches the sink or its internals: no module but
        # middleware_sink.py names it or `_post_records`, and `._send(` is
        # called only by a module on a `_send` of its own (additions.py and
        # the task-flow notifier each define one; neither is the sink's).
        app = folder.parents[1]
        self.assertEqual(app.name, "app")
        own_send = re.compile(r"^\s*def _send\(", re.MULTILINE)
        offenders = []
        for path in app.rglob("*.py"):
            if path.name == "middleware_sink.py":
                continue
            source = path.read_text(encoding="utf-8")
            for word in ("middleware_sink", "MiddlewareSink", "_post_records"):
                if word in source:
                    offenders.append((path.name, word))
            if "._send(" in source and not own_send.search(source):
                offenders.append((path.name, "._send("))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
