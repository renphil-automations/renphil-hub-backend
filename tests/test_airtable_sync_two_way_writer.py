"""The 2-way sync's Airtable writer on its own (plan_airtable_two_way_sync
§5.8, §5.9; middleware plan §5, phase C-2).

Since C-2 the writer is a thin layer over the middleware sink: the classes
from `SinkWriterBase` on test it on the REAL sink over an in-memory
middleware (tests/airtable_sync_fake_middleware.py). Nothing is ever sent.

The tests of the DIRECT writer (pyairtable, formula locators, conversion
by the live schema, write targets, bridge fields) went with it in C-2.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import requests

from app.services.airtable_sync import airtable_writer as w
from app.services.airtable_sync import middleware_sink
from app.services.airtable_sync.airtable_writer import AirtableWriter
from app.services.airtable_sync.settings_service import AirtableSyncError
from tests.airtable_sync_fake_middleware import FakeMiddleware, make_sink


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
def make_settings(**overrides):
    return SimpleNamespace(**{**READ_SETTINGS, **overrides})


def all_on(**overrides):
    return make_settings(
        AIRTABLE_SYNC_WRITE_SCOPES=True,
        AIRTABLE_SYNC_WRITE_USERS=True,
        AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=True,
        **overrides,
    )


# ---------------------------------------------------------
# The switches
# ---------------------------------------------------------


class SwitchTests(unittest.TestCase):
    """The switches themselves (the operations under a switch that is off
    are SinkSwitchTests)."""

    def test_off_by_default(self):
        self.assertEqual(w.write_modes(make_settings()), {
            "scopes": "simulated", "users": "simulated", "program_roles": "simulated",
        })
        self.assertEqual(
            w.simulated_reasons(make_settings()),
            {"scopes": w.REASON_TABLE_SWITCH, "users": w.REASON_TABLE_SWITCH, "program_roles": w.REASON_TABLE_SWITCH},
        )

    def test_modes_from_switches(self):
        self.assertEqual(
            w.write_modes(make_settings(AIRTABLE_SYNC_WRITE_USERS=True, AIRTABLE_SYNC_WRITE_SCOPES="true")),
            {"scopes": "live", "users": "live", "program_roles": "simulated"},
        )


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
        `.request(`) on something. Exactly ONE does since C-2:
        middleware_sink.py. The writer is a layer over it and sends nothing
        (it does not even import an HTTP library)."""
        import pathlib
        import re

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
        self.assertEqual(writers, {"middleware_sink.py"})

        # The writer and the 2-way module know nothing of HTTP, of the
        # middleware's address or key, or of pyairtable.
        for name in ("airtable_writer.py", "two_way.py", "additions.py", "sent_markers.py"):
            source = (folder / name).read_text(encoding="utf-8")
            self.assertIsNone(http_import.search(source), name)
            for word in ("AIRTABLE_MIDDLEWARE_URL", "AIRTABLE_MIDDLEWARE_API_KEY", "MIDDLEWARE_PATHS", "X-API-Key",
                         "pyairtable", "filterByFormula", "typecast"):
                self.assertNotIn(word, source.replace("`typecast` does not exist here", ""), (name, word))
        reader = (folder / "middleware_source.py").read_text(encoding="utf-8")
        self.assertIsNone(write_call.search(reader))
        self.assertIsNone(re.search(r"\b(POST|PATCH|DELETE)\b", reader.split('"""', 2)[2]))

        # Who reaches the sink. Wired on purpose in C-2: the writer (its
        # constants and cell shapes), two_way.py (THE place a sink is built,
        # in `make_writer`), additions.py and runner.py (its failure rules
        # and constants). No other module of the app names it; nothing but
        # the sink names `_post_records`; and `._send(` is called only by a
        # module on a `_send` of its own (additions.py and the task-flow
        # notifier each define one; neither is the sink's).
        app = folder.parents[1]
        self.assertEqual(app.name, "app")
        own_send = re.compile(r"^\s*def _send\(", re.MULTILINE)
        users, builders, offenders = set(), set(), []
        for path in app.rglob("*.py"):
            if path.name == "middleware_sink.py":
                continue
            source = path.read_text(encoding="utf-8")
            if "middleware_sink" in source or "MiddlewareSink" in source:
                users.add(path.name)
            if re.search(r"MiddlewareSink\(", source):
                builders.add(path.name)
            if "_post_records" in source:
                offenders.append((path.name, "_post_records"))
            if "._send(" in source and not own_send.search(source):
                offenders.append((path.name, "._send("))
        self.assertEqual(users, {"airtable_writer.py", "two_way.py", "additions.py", "runner.py"})
        self.assertEqual(builders, {"two_way.py"})
        self.assertEqual(offenders, [])

    def test_the_writer_holds_a_sink_and_nothing_else(self):
        import inspect

        self.assertEqual(list(inspect.signature(AirtableWriter.__init__).parameters), ["self", "sink"])
        for name in ("PyairtableSink", "Locator", "build_write_config", "convert_value", "WriteConfig", "WriteTarget",
                     "FieldInfo", "TableRef", "set_id_list", "bridge_cell", "origin_field", "origin_hub_value"):
            self.assertFalse(hasattr(w, name), name)
            self.assertFalse(hasattr(AirtableWriter, name), name)


# ---------------------------------------------------------
# C-2: the writer on the middleware sink
# ---------------------------------------------------------

CL_TABLE, PR_TABLE, US_TABLE, RO_TABLE = "tblHubClusters000", "tblHubPrograms000", "tblHubUsers000000", "tblHubRoles000000"
REC4 = "recDDDDDDDDDDDDD4"


def middleware_tables():
    """The direct source's shape, as the fake reader of the other 2-way
    tests serves it (and the fake middleware translates)."""
    return {
        CL_TABLE: {"fields": {"Name", "Record Id"}, "records": [{"id": "recAPIc1", "fields": {"Name": "Space", "Record Id": REC1}}]},
        PR_TABLE: {
            "fields": {"Name", "Record ID", "Cluster Record Id"},
            "records": [{"id": "recAPIp1", "fields": {"Name": "Astro", "Record ID": REC2, "Cluster Record Id": REC1}}],
        },
        US_TABLE: {
            "fields": {"Name", "Record ID", "Work Email"},
            "records": [{"id": "recAPIu1", "fields": {"Name": "Ada", "Record ID": REC3, "Work Email": "ada@renphil.org"}}],
        },
        RO_TABLE: {
            "fields": {"Employee Record ID", "Original Program Record ID", "Designation"},
            "records": [
                {"id": ROW1, "fields": {"Employee Record ID": REC3, "Original Program Record ID": REC2, "Designation": "Member"}}
            ],
        },
    }


class SinkWriterBase(unittest.TestCase):
    """The writer on the REAL sink over the in-memory middleware."""

    def setUp(self):
        self.tables = middleware_tables()
        self.settings = all_on()
        self.fake = FakeMiddleware(self.tables, self.settings)

    def writer(self, settings=None):
        return AirtableWriter(make_sink(self.fake, settings if settings is not None else self.settings))

    def fails(self, code, fn, *args, **kwargs):
        with self.assertRaises(AirtableSyncError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        self.assertNotIn("—", ctx.exception.message)
        return ctx.exception

    def rows(self, table):
        return self.tables[table]["records"]


class SinkLocateTests(SinkWriterBase):
    def test_a_row_is_found_by_its_record_id_with_one_table_read(self):
        row_ = self.writer().locate("clusters", REC1, ["name"])
        self.assertEqual((row_.entity, row_.row_id), ("clusters", REC1))
        self.assertEqual(row_.value("name"), "Space")
        # The fields asked for, plus Record ID, by the middleware's keys.
        self.assertEqual(self.fake.calls, [("GET", "clusters", ("name", "record_id"))])

    def test_a_bad_record_id_is_refused_before_any_call(self):
        writer = self.writer()
        for bad in ("", "rec123", "appAAAAAAAAAAAAAA", "recAAAAAAAAAAAAA1' OR 1=1", None):
            self.fails(w.INVALID_VALUE, writer.locate, "clusters", bad, ["name"])
        self.fails(w.INVALID_VALUE, writer.find_pair, "nope", REC2)
        self.assertEqual(self.fake.calls, [])

    def test_no_row_is_not_found_and_names_the_table(self):
        err = self.fails(w.AIRTABLE_RECORD_NOT_FOUND, self.writer().locate, "programs", REC4, ["name"])
        self.assertIn("Programs", err.message)

    def test_the_pair_is_found_whether_the_ids_come_as_lists_or_as_text(self):
        for as_lists in (True, False):
            with self.subTest(as_lists=as_lists):
                self.fake.ids_as_lists = as_lists
                row_ = self.writer().locate_pair(REC3, REC2)
                self.assertEqual(row_.row_id, ROW1)
                self.assertEqual(row_.value("designation"), "Member")
                self.assertEqual(w.record_ids(row_.value("employee_record_id")), [REC3])

    def test_zero_and_two_rows_of_a_pair(self):
        writer = self.writer()
        err = self.fails(w.AIRTABLE_RECORD_NOT_FOUND, writer.locate_pair, REC3, REC1)
        self.assertIn("Program Roles", err.message)
        self.rows(RO_TABLE).append(
            {"id": ROW2, "fields": {"Employee Record ID": REC3, "Original Program Record ID": REC2, "Designation": "Advisor"}}
        )
        err = self.fails(w.AIRTABLE_RECORD_AMBIGUOUS, writer.locate_pair, REC3, REC2)
        self.assertEqual(sorted(err.details["row_ids"]), [ROW1, ROW2])
        self.assertEqual(len(writer.find_pair(REC3, REC2)), 2)
        self.assertEqual(self.fake.writes(), [])

    def test_a_row_holding_two_ids_is_not_the_pair(self):
        self.rows(RO_TABLE)[0]["fields"]["Employee Record ID"] = f"{REC3}, {REC1}"
        self.assertEqual(self.writer().find_pair(REC3, REC2), [])

    def test_a_name_is_matched_trimmed_and_whatever_the_case(self):
        writer = self.writer()
        self.assertEqual([r.row_id for r in writer.find_named("clusters", "  sPACE ")], [REC1])
        self.assertEqual(writer.find_named("clusters", "Spac"), [])
        self.fails(w.INVALID_VALUE, writer.find_named, "clusters", "  ")

    def test_record_ids_reads_text_a_list_and_nothing(self):
        self.assertEqual(w.record_ids(REC1), [REC1])
        self.assertEqual(w.record_ids(f" {REC1} , {REC2},{REC1}"), [REC1, REC2])
        self.assertEqual(w.record_ids([REC1, f" {REC2} ", REC1]), [REC1, REC2])
        self.assertEqual(w.record_ids(None), [])
        self.assertEqual(w.record_ids([]), [])
        self.assertEqual(w.record_ids(""), [])


class SinkWriteTests(SinkWriterBase):
    def test_update_sends_one_patch_of_the_cell_after_the_sinks_own_read(self):
        writer = self.writer()
        row_ = writer.locate("clusters", REC1, ["name"])
        result = writer.update_located(row_, {"name": " Deep Space "})
        self.assertTrue(result.written)
        self.assertEqual((result.row_id, dict(result.sent)), (REC1, {"name": "Deep Space"}))
        self.assertEqual(self.rows(CL_TABLE)[0]["fields"]["Name"], "Deep Space")
        self.assertEqual(self.fake.writes(), [("PATCH", "clusters", REC1, {"name": "Deep Space"})])
        # The writer's read, then the sink's read just before the write.
        self.assertEqual(len(self.fake.gets("clusters")), 2)

    def test_a_row_that_changed_since_the_read_is_not_written(self):
        writer = self.writer()
        row_ = writer.locate("clusters", REC1, ["name"])

        def change(entity, n):
            self.rows(CL_TABLE)[0]["fields"]["Name"] = "Renamed in Airtable"

        self.fake.on_get = change
        self.fails(middleware_sink.AIRTABLE_CHANGED, writer.update_located, row_, {"name": "Deep Space"})
        self.assertEqual(self.fake.writes(), [])

    def test_a_cell_that_was_not_read_cant_be_written(self):
        writer = self.writer()
        row_ = writer.locate("programs", REC2, ["name"])
        with self.assertRaises(ValueError):
            writer.update_located(row_, {"cluster_record_ids": [REC1]})
        self.assertEqual(self.fake.writes(), [])

    def test_the_cluster_list_is_one_patch_of_the_full_list(self):
        self.rows(CL_TABLE).append({"id": "recAPIc2", "fields": {"Name": "Bio", "Record Id": REC4}})
        writer = self.writer()
        row_ = writer.locate("programs", REC2, ["cluster_record_ids"])
        self.assertEqual(w.record_ids(row_.value("cluster_record_ids")), [REC1])
        result = writer.update_located(row_, {"cluster_record_ids": [REC1, REC4]})
        self.assertEqual(self.fake.writes(), [("PATCH", "programs", REC2, {"cluster_record_id": [REC1, REC4]})])
        self.assertEqual(dict(result.sent), {"cluster_record_id": [REC1, REC4]})
        self.assertEqual(self.rows(PR_TABLE)[0]["fields"]["Cluster Record Id"], f"{REC1}, {REC4}")
        # An empty list empties the cell: never a word for "empty".
        row_ = writer.locate("programs", REC2, ["cluster_record_ids"])
        writer.update_located(row_, {"cluster_record_ids": []})
        self.assertEqual(self.fake.writes()[-1], ("PATCH", "programs", REC2, {"cluster_record_id": []}))
        self.assertNotIn("Cluster Record Id", self.rows(PR_TABLE)[0]["fields"])

    def test_the_users_table_can_never_be_updated(self):
        writer = self.writer()
        row_ = writer.locate("users", REC3, ["work_email"])
        self.fails(middleware_sink.OPERATION_NOT_ALLOWED, writer.update_located, row_, {"work_email": "new@renphil.org"})
        self.assertEqual(self.fake.writes(), [])

    def test_only_a_program_roles_row_is_deleted(self):
        writer = self.writer()
        cluster = writer.locate("clusters", REC1, ["name"])
        self.fails(w.DELETE_NOT_ALLOWED, writer.delete_located, cluster)
        role = writer.locate_pair(REC3, REC2)
        result = writer.delete_located(role)
        self.assertTrue(result.written)
        self.assertEqual(self.fake.writes(), [("DELETE", "program_roles", ROW1)])
        self.assertEqual(self.rows(RO_TABLE), [])
        self.assertEqual(len(self.rows(CL_TABLE)), 1)

    def test_a_row_whose_designation_changed_is_not_deleted(self):
        writer = self.writer()
        role = writer.locate_pair(REC3, REC2)
        self.rows(RO_TABLE)[0]["fields"]["Designation"] = "Advisor"
        self.fails(middleware_sink.AIRTABLE_CHANGED, writer.delete_located, role)
        self.assertEqual(self.fake.writes(), [])

    def test_a_designation_is_one_patch_by_its_name(self):
        writer = self.writer()
        role = writer.locate_pair(REC3, REC2)
        result = writer.update_located(role, {"designation": "Advisor"})
        self.assertEqual(self.fake.writes(), [("PATCH", "program_roles", ROW1, {"designation": "Advisor"})])
        self.assertTrue(result.written)

    def test_a_cluster_is_created_with_its_name_and_origin_hub(self):
        result = self.writer().create_scope("clusters", " Bio ")
        self.assertTrue(result.written)
        self.assertEqual(self.fake.writes(), [("POST", "clusters", [{"name": "Bio", w.ORIGIN_FIELD: w.ORIGIN_HUB_VALUE}])])
        new = self.rows(CL_TABLE)[-1]
        self.assertEqual((new["id"], new["fields"]["Name"], new["fields"]["Origin"]), (result.row_id, "Bio", "Hub"))
        # One read for the duplicate check, before the create.
        self.assertEqual([c[0] for c in self.fake.calls], ["GET", "POST"])

    def test_a_name_a_row_already_has_is_not_created_again(self):
        err = self.fails(w.AIRTABLE_RECORD_EXISTS, self.writer().create_scope, "clusters", "space")
        self.assertEqual(err.details["row_ids"], [REC1])
        self.assertEqual(self.fake.writes(), [])

    def test_a_program_is_not_created_while_the_constant_is_off(self):
        # (Rewritten for C-3: the constant is on in the source, MW40; off is patched.)
        with mock.patch.object(middleware_sink, "PROGRAM_CREATE_ENABLED", False):
            self.fails(middleware_sink.PROGRAM_CREATE_OFF, self.writer().create_scope, "programs", "New Program", [REC1])
        self.assertEqual(self.fake.calls, [])  # refused before any read

    def test_a_program_is_created_with_its_clusters_once_the_constant_allows_it(self):
        with mock.patch.object(middleware_sink, "PROGRAM_CREATE_ENABLED", True):
            result = self.writer().create_scope("programs", "New Program", [REC1, REC1])
        self.assertEqual(
            self.fake.writes(),
            [("POST", "programs", [{"name": "New Program", "origin": "Hub", "cluster_record_id": [REC1]}])],
        )
        self.assertEqual(self.rows(PR_TABLE)[-1]["fields"]["Cluster Record Id"], REC1)
        self.assertTrue(result.written)
        with self.assertRaises(ValueError):
            self.writer().create_scope("clusters", "X", [REC1])  # a cluster has no clusters

    def test_a_program_roles_row_is_created_from_the_three_real_fields(self):
        result = self.writer().create_program_role(REC3, REC4, "Advisor")
        self.assertEqual(
            self.fake.writes(),
            [("POST", "program_roles", [{"employee_record_id": [REC3], "original_program_record_id": [REC4], "designation": "Advisor"}])],
        )
        new = self.rows(RO_TABLE)[-1]
        self.assertEqual(new["id"], result.row_id)
        self.assertEqual(
            new["fields"], {"Employee Record ID": REC3, "Original Program Record ID": REC4, "Designation": "Advisor"}
        )

    def test_a_pair_that_has_a_row_is_not_created_again_in_either_id_form(self):
        for as_lists in (True, False):
            with self.subTest(as_lists=as_lists):
                self.fake.ids_as_lists = as_lists
                err = self.fails(w.AIRTABLE_RECORD_EXISTS, self.writer().create_program_role, REC3, REC2, "Advisor")
                self.assertEqual(err.details["row_ids"], [ROW1])
        self.assertEqual(self.fake.writes(), [])

    def test_a_create_is_validated_before_any_call(self):
        writer = self.writer()
        self.fails(w.INVALID_VALUE, writer.create_program_role, REC3, "not-an-id", "Advisor")
        self.fails(w.INVALID_VALUE, writer.create_program_role, REC3, REC4, "  ")
        self.fails(w.INVALID_VALUE, writer.create_scope, "clusters", "   ")
        self.fails(w.FIELD_NOT_WRITABLE, writer.cells, "clusters", {"record_id": REC1})
        self.assertEqual(self.fake.calls, [])

    def test_a_create_whose_answer_never_arrives_is_outcome_unknown(self):
        self.fake.fail["POST"] = requests.exceptions.ReadTimeout("no answer")
        with self.assertLogs(middleware_sink.logger, level="WARNING"):
            err = self.fails(middleware_sink.OUTCOME_UNKNOWN, self.writer().create_scope, "clusters", "Bio")
        self.assertEqual(err.details["cause"], middleware_sink.CAUSE_TIMEOUT)
        self.assertEqual(len(self.fake.writes()), 1)  # sent once, never repeated


class SinkSwitchTests(SinkWriterBase):
    def test_a_table_that_is_off_simulates_every_operation_but_still_reads_and_validates(self):
        writer = self.writer(make_settings())
        self.assertFalse(writer.is_live("clusters"))
        update = writer.update_located(writer.locate("clusters", REC1, ["name"]), {"name": "New"})
        create = writer.create_scope("clusters", "Other")
        role = writer.create_program_role(REC3, REC4, "Advisor")
        delete = writer.delete_located(writer.locate_pair(REC3, REC2))
        for result in (update, create, role, delete):
            self.assertTrue(result.simulated)
            self.assertFalse(result.written)
        self.assertEqual((update.row_id, dict(update.sent)), (REC1, {"name": "New"}))
        self.assertEqual(update.before["name"], "Space")
        self.assertIsNone(create.row_id)
        self.assertEqual(dict(create.sent), {"name": "Other", "origin": "Hub"})
        self.assertEqual(delete.before["designation"], "Member")
        self.assertEqual(self.fake.writes(), [])
        self.assertTrue(self.fake.gets())
        # Still validated, still checked for duplicates and for a stale row.
        self.fails(w.INVALID_VALUE, writer.create_program_role, REC3, "bad", "Advisor")
        self.fails(w.AIRTABLE_RECORD_EXISTS, writer.create_scope, "clusters", "Space")
        row_ = writer.locate("clusters", REC1, ["name"])
        self.rows(CL_TABLE)[0]["fields"]["Name"] = "Changed"
        self.fails(middleware_sink.AIRTABLE_CHANGED, writer.update_located, row_, {"name": "New"})
        self.assertEqual(self.fake.writes(), [])

    def test_one_switch_on_the_others_off(self):
        writer = self.writer(make_settings(AIRTABLE_SYNC_WRITE_PROGRAM_ROLES=True))
        self.assertEqual(
            [writer.is_live(e) for e in ("clusters", "programs", "users", "program_roles")], [False, False, False, True]
        )
        roles = writer.update_located(writer.locate_pair(REC3, REC2), {"designation": "Advisor"})
        scopes = writer.update_located(writer.locate("clusters", REC1, ["name"]), {"name": "X"})
        self.assertTrue(roles.written)
        self.assertTrue(scopes.simulated)
        self.assertEqual(self.fake.writes(), [("PATCH", "program_roles", ROW1, {"designation": "Advisor"})])
        with self.assertRaises(ValueError):
            writer.is_live("nope")


class RecordIdRuleTests(SinkWriterBase):
    """A created row is linked by the id the create returns only when one
    read shows that row with a "Record ID" that is that very id."""

    def created(self, entity="clusters"):
        writer = self.writer()
        if entity == "clusters":
            return writer, writer.create_scope("clusters", "Bio")
        return writer, writer.create_program_role(REC3, REC4, "Advisor")

    def test_the_returned_id_links_when_the_row_reads_back_with_it(self):
        for entity in ("clusters", "program_roles"):
            with self.subTest(entity=entity):
                writer, result = self.created(entity)
                self.assertEqual(writer.linkable_row_id(result), result.row_id)
                self.assertEqual(self.fake.calls[-1], ("GET", entity, ("record_id",)))

    def test_a_record_id_that_comes_back_as_a_list_links_too(self):
        self.fake.created_record_id = lambda new_id: [new_id]
        writer, result = self.created()
        self.assertEqual(writer.linkable_row_id(result), result.row_id)

    def test_a_different_record_id_is_never_linked(self):
        for entity in ("clusters", "program_roles"):
            for other in (REC4, [REC4], lambda new_id: f"{new_id}, {REC4}"):
                with self.subTest(entity=entity, other=other):
                    self.setUp()
                    self.fake.created_record_id = other
                    writer, result = self.created(entity)
                    self.assertTrue(result.written)
                    self.assertIsNone(writer.linkable_row_id(result))

    def test_a_row_that_cant_be_read_back_is_never_linked(self):
        self.fake.hide_created = True
        writer, result = self.created()
        self.assertIsNone(writer.linkable_row_id(result))

    def test_a_failed_read_back_is_never_linked_and_never_raises(self):
        writer, result = self.created()
        self.fake.fail["GET"] = 503
        with self.assertLogs(middleware_sink.logger, level="WARNING"):
            self.assertIsNone(writer.linkable_row_id(result))

    def test_any_other_failure_of_the_read_back_is_not_linked_and_never_raises(self):
        # The row was created: an error here would roll the caller back
        # with no marker, so EVERY failure ends as "not linked".
        secret = "sk-not-in-the-log"
        for boom in (RuntimeError(secret), KeyError(secret), TypeError(secret), ValueError(secret)):
            with self.subTest(boom=type(boom).__name__):
                self.setUp()
                writer, result = self.created()
                self.assertTrue(result.written)
                with mock.patch.object(writer.sink, "read_records", side_effect=boom), self.assertLogs(w.logger, level="WARNING") as logs:
                    self.assertIsNone(writer.linkable_row_id(result))
                self.assertNotIn(secret, " ".join(logs.output))  # the class name only
                self.assertIn(type(boom).__name__, " ".join(logs.output))
        # ... and so does an answer of an odd shape.
        for odd in ("text", ["x"], 3, {"fields": "text"}, {"fields": ["x"]}):
            with self.subTest(odd=odd):
                self.setUp()
                writer, result = self.created()
                with mock.patch.object(writer.sink, "read_records", return_value={result.row_id: odd}):
                    with self.assertLogs(w.logger, level="WARNING"):
                        self.assertIsNone(writer.linkable_row_id(result))
        self.setUp()
        writer, result = self.created()
        with mock.patch.object(writer.sink, "read_records", return_value=None), self.assertLogs(w.logger, level="WARNING"):
            self.assertIsNone(writer.linkable_row_id(result))

    def test_a_simulated_create_has_nothing_to_link(self):
        writer = self.writer(make_settings())
        result = writer.create_scope("clusters", "Bio")
        self.assertIsNone(writer.linkable_row_id(result))
        self.assertEqual(self.fake.writes(), [])


class GeneralFailureTests(unittest.TestCase):
    def test_the_writers_own_list_is_part_of_the_sinks(self):
        self.assertEqual(
            w.GENERAL_FAILURE_CODES,
            {w.AIRTABLE_TOKEN_REFUSED, w.AIRTABLE_UNREACHABLE, w.WRITEBACK_NOT_CONFIGURED},
        )
        self.assertLessEqual(w.GENERAL_FAILURE_CODES, middleware_sink.GENERAL_FAILURE_CODES)
        for code in w.GENERAL_FAILURE_CODES:
            self.assertTrue(w.is_general_failure(AirtableSyncError(code, "m")))
            self.assertTrue(middleware_sink.is_general_middleware_failure(AirtableSyncError(code, "m")))
        for code in (w.AIRTABLE_WRITE_FAILED, w.AIRTABLE_RECORD_NOT_FOUND, w.AIRTABLE_RECORD_AMBIGUOUS,
                     w.AIRTABLE_RECORD_EXISTS, w.FIELD_NOT_WRITABLE, w.INVALID_OPTION,
                     w.AIRTABLE_FIELD_MISSING, w.INVALID_VALUE):
            self.assertFalse(w.is_general_failure(AirtableSyncError(code, "m")))
        self.assertFalse(w.is_general_failure(ValueError("x")))

    def test_origin_is_a_constant(self):
        self.assertEqual((w.ORIGIN_FIELD, w.ORIGIN_HUB_VALUE), ("origin", "Hub"))
        for entity in ("clusters", "programs"):
            self.assertIn(w.ORIGIN_FIELD, middleware_sink.ENTITIES[entity].create)


if __name__ == "__main__":
    unittest.main()
