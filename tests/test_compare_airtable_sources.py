"""scripts/compare_airtable_sources.py (AI Docs/plan_airtable_middleware_2026-12-10.md
§3.7, A-3): the direct read vs the middleware's, read-only.

Neither Airtable nor the middleware is called: both sides are in-memory fake
sources (phase 2's FakeSource keyed by table id for the direct read, the
same keyed by entity for the middleware, the way MiddlewareSource is).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.test_airtable_sync_phase2 import (  # noqa: E402  (sets the placeholder DB env first)
    PAT,
    SETTINGS,
    T_CLUSTERS,
    T_PROGRAMS,
    T_ROLES,
    T_USERS,
    FakeSource,
)

from app.services.airtable_sync.airtable_reader import (  # noqa: E402
    MIDDLEWARE_DOCUMENTED_FIELDS,
    FieldsNotAllowedError,
)

_PATH = os.path.join(os.path.dirname(__file__), "..", "scripts", "compare_airtable_sources.py")
_spec = importlib.util.spec_from_file_location("compare_airtable_sources", _PATH)
script = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = script  # dataclasses look their module up there
_spec.loader.exec_module(script)

MW_KEY = "mwKEY-0123456789-VERY-SECRET"
ALL_SETTINGS = SimpleNamespace(
    **SETTINGS,
    AIRTABLE_SYNC_SOURCE="",
    AIRTABLE_MIDDLEWARE_URL="https://mw.example.test",
    AIRTABLE_MIDDLEWARE_API_KEY=MW_KEY,
)

# Ada's Department and Bio are personal data: neither may be printed.
SECRET_VALUES = ("Finance Team", "Studio Team", "Ada's private bio")


def direct_tables() -> dict:
    """The copies, in the settings' field names (copy API ids differ from
    the Record ID column)."""
    return {
        T_CLUSTERS: {
            "fields": {"Name", "Record Id"},
            "records": [
                {"id": "recCOPYc1", "fields": {"Name": "Space", "Record Id": "recCL1"}},
                {"id": "recCOPYc2", "fields": {"Name": "AI for Science", "Record Id": "recCL2"}},
            ],
        },
        T_PROGRAMS: {
            "fields": {"Name", "Record ID", "Cluster Record Id", "Program Cluster"},
            "records": [
                {"id": "recCOPYp1", "fields": {"Name": "Space Science", "Record ID": "recP1", "Cluster Record Id": "recCL1", "Program Cluster": ["recCOPYc1"]}},
                {"id": "recCOPYp2", "fields": {"Name": "AI for Math", "Record ID": "recP2", "Cluster Record Id": "recCL2"}},
            ],
        },
        T_USERS: {
            "fields": {"Name", "Record ID", "Work Email", "Alias Email", "Employment Type"},
            "records": [
                {"id": "recCOPYu1", "fields": {"Name": "Ada", "Record ID": "recU1", "Work Email": "ada@renphil.org", "Employment Type": ["Staff", "Fellow"]}},
                {"id": "recCOPYu2", "fields": {"Name": "Bob", "Record ID": "recU2", "Work Email": "bob@renphil.org"}},
            ],
        },
        T_ROLES: {
            "fields": {"Employee Record ID", "Original Program Record ID", "Designation"},
            "records": [
                {"id": "recCOPYr1", "fields": {"Employee Record ID": "recU1", "Original Program Record ID": "recP1", "Designation": "Member"}},
                {"id": "recCOPYr2", "fields": {"Employee Record ID": "recU2", "Original Program Record ID": "recP2", "Designation": "Program Lead"}},
            ],
        },
    }


def mw_tables() -> dict:
    """The same data through the middleware, in keys, record ids as arrays."""
    def table(entity, records):
        return {"fields": set(MIDDLEWARE_DOCUMENTED_FIELDS[entity]), "records": records}

    return {
        "clusters": table("clusters", [
            {"id": "recCL1", "fields": {"record_id": "recCL1", "name": "Space"}},
            {"id": "recCL2", "fields": {"record_id": "recCL2", "name": "AI for Science"}},
        ]),
        "programs": table("programs", [
            {"id": "recP1", "fields": {"record_id": "recP1", "name": "Space Science", "cluster_record_id": ["recCL1"], "program_cluster": ["recCL1"]}},
            {"id": "recP2", "fields": {"record_id": "recP2", "name": "AI for Math", "cluster_record_id": ["recCL2"]}},
        ]),
        "users": table("users", [
            # Same set of Employment Types in another order: not a difference.
            {"id": "recU1", "fields": {"record_id": "recU1", "name": "Ada", "work_email": "ada@renphil.org", "employment_type": ["Fellow", "Staff"], "department": "Finance Team", "bio": "Ada's private bio"}},
            {"id": "recU2", "fields": {"record_id": "recU2", "name": "Bob", "work_email": "bob@renphil.org", "department": "Studio Team"}},
        ]),
        "program_roles": table("program_roles", [
            {"id": "recR1", "fields": {"employee_record_id": ["recU1"], "original_program_record_id": ["recP1"], "designation": "Member"}},
            {"id": "recR2", "fields": {"employee_record_id": ["recU2"], "original_program_record_id": ["recP2"], "designation": "Program Lead"}},
        ]),
    }


class CompareCase(unittest.TestCase):
    def run_compare(self, direct=None, middleware=None, cap=20) -> tuple[dict, str]:
        cfgs = script.configs(ALL_SETTINGS)
        d = script.read_side(FakeSource(direct or direct_tables()), cfgs["direct"])
        m = script.read_side(FakeSource(middleware or mw_tables()), cfgs["middleware"])
        report = script.compare(d, m)
        return report, "\n".join(script.format_report(report, cap))


class TestCompare(CompareCase):
    def test_the_same_data_through_both_sources(self) -> None:
        report, out = self.run_compare()
        for entity in ("clusters", "programs", "users", "program_roles"):
            self.assertEqual(report[entity]["counts"], {"direct": 2, "middleware": 2}, entity)
            self.assertEqual(report[entity]["matched"], 2, entity)
            self.assertEqual(report[entity]["only"], {"direct": [], "middleware": []}, entity)
        # Arrays vs text record ids and a reordered multi-select are no difference.
        self.assertEqual(report["users"]["fields"], {})
        self.assertEqual(report["program_roles"]["fields"], {})
        self.assertEqual(report["programs"]["fields"]["cluster_links"]["rows"], 1)
        self.assertIn("link holds the linked table's record ids", out)
        # Department and Bio are read only through the middleware (not in the copy).
        self.assertLessEqual({"bio", "department"}, set(report["users"]["read_one_side"]["middleware"]))
        self.assertIn("not read from direct (not in the table): department, start_date", out)
        self.assertIn("RESULT: differences found", out)

    def test_no_differences_says_so(self) -> None:
        direct, mw = direct_tables(), mw_tables()
        direct[T_PROGRAMS]["records"][0]["fields"].pop("Program Cluster")
        mw["programs"]["records"][0]["fields"].pop("program_cluster")
        _, out = self.run_compare(direct, mw)
        self.assertIn("RESULT: no differences", out)

    def test_ids_on_one_side_duplicates_and_blank_ids(self) -> None:
        mw = mw_tables()
        mw["users"]["records"].append({"id": "recU3", "fields": {"record_id": "recU3", "name": "Cy", "work_email": "cy@renphil.org"}})
        mw["users"]["records"].append({"id": "recU4", "fields": {"name": "No id"}})
        direct = direct_tables()
        direct[T_USERS]["records"].append({"id": "recCOPYu9", "fields": {"Name": "Bob again", "Record ID": "recU2"}})
        report, out = self.run_compare(direct, mw)
        users = report["users"]
        self.assertEqual(users["only"], {"direct": [], "middleware": ["recU3"]})
        self.assertEqual(users["duplicates"]["direct"], ["recU2"])
        self.assertEqual(users["blank_keys"]["middleware"], 1)
        self.assertIn("only in middleware: 1: recU3", out)
        self.assertIn("more than once in direct: recU2", out)
        self.assertIn("rows with no Record ID in middleware: 1", out)

    def test_users_values_are_never_printed_only_shapes(self) -> None:
        direct = direct_tables()
        direct[T_USERS]["fields"] |= {"Department", "Bio"}
        direct[T_USERS]["records"][0]["fields"]["Department"] = "Studio Team"
        direct[T_USERS]["records"][0]["fields"]["Bio"] = "Ada's private bio"
        mw = mw_tables()
        mw["users"]["records"][0]["fields"]["bio"] = ["recAAAAAAAAAAAAAA"]
        cfgs = script.configs(SimpleNamespace(**{**vars(ALL_SETTINGS), "USERS_BIO_FIELD": "Bio"}))
        report = script.compare(
            script.read_side(FakeSource(direct), cfgs["direct"]), script.read_side(FakeSource(mw), cfgs["middleware"])
        )
        out = "\n".join(script.format_report(report))
        self.assertEqual(report["users"]["fields"]["department"]["rows"], 2)
        self.assertNotIn("values", report["users"]["fields"]["department"])
        self.assertIn("shape direct -> middleware: text -> list of 1 record id: 1", out)
        self.assertIn("shape direct -> middleware: blank -> text: 1", out)
        for value in SECRET_VALUES:
            self.assertNotIn(value, out)

    def test_values_are_printed_for_programs_and_roles(self) -> None:
        mw = mw_tables()
        mw["programs"]["records"][1]["fields"]["name"] = "AI for Mathematics"
        mw["program_roles"]["records"][0]["fields"]["designation"] = "Program Lead"
        report, out = self.run_compare(middleware=mw)
        self.assertIn("recP2: direct 'AI for Math' | middleware 'AI for Mathematics'", out)
        self.assertIn("recU1|recP1: direct 'Member' | middleware 'Program Lead'", out)
        self.assertEqual(report["program_roles"]["fields"]["designation"]["rows"], 1)

    def test_headshots_are_compared_by_attachment_id(self) -> None:
        direct = direct_tables()
        direct[T_USERS]["fields"].add("Headshot")
        settings = SimpleNamespace(**{**vars(ALL_SETTINGS), "USERS_HEADSHOT_FIELD": "Headshot"})
        direct[T_USERS]["records"][0]["fields"]["Headshot"] = [{"id": "attCOPY1", "filename": "a.png", "url": "u1"}]
        direct[T_USERS]["records"][1]["fields"]["Headshot"] = [{"id": "attSAME", "filename": "b.png", "url": "u2"}]
        mw = mw_tables()
        mw["users"]["records"][0]["fields"]["headshot"] = [{"id": "attORIG1", "filename": "a.png", "url": "u9"}]
        mw["users"]["records"][1]["fields"]["headshot"] = [{"id": "attSAME", "filename": "b.png", "url": "u8"}]
        cfgs = script.configs(settings)
        report = script.compare(
            script.read_side(FakeSource(direct), cfgs["direct"]), script.read_side(FakeSource(mw), cfgs["middleware"])
        )
        self.assertEqual(report["users"]["fields"]["headshot"]["rows"], 1)
        self.assertIn("uploaded again", "\n".join(script.format_report(report)))

    def test_middleware_record_id_not_its_own_id(self) -> None:
        mw = mw_tables()
        mw["clusters"]["records"][0]["id"] = "recOTHER"
        report, out = self.run_compare(middleware=mw)
        self.assertEqual(report["clusters"]["record_id_not_own_id"], ["recOTHER"])
        self.assertIn("middleware records whose Record ID is not their own id: recOTHER", out)

    def test_lists_are_capped(self) -> None:
        mw = mw_tables()
        for i in range(5):
            mw["clusters"]["records"].append({"id": f"recX{i}", "fields": {"record_id": f"recX{i}", "name": f"X{i}"}})
        _, out = self.run_compare(middleware=mw, cap=2)
        self.assertIn("only in middleware: 5: recX0, recX1 ... and 3 more", out)


class TestRead(CompareCase):
    def test_a_refused_field_is_read_without_and_reported(self) -> None:
        class Refusing(FakeSource):
            refused = False

            def records(self, table_id, field_names):
                if table_id == "users" and not self.refused and "bio" in field_names:
                    self.refused = True
                    raise FieldsNotAllowedError("refused", ["bio"])
                return super().records(table_id, field_names)

        cfgs = script.configs(ALL_SETTINGS)
        read = script.read_side(Refusing(mw_tables()), cfgs["middleware"])
        self.assertEqual(read["users"].not_read["bio"], "not allowed by the middleware")
        self.assertNotIn("bio", read["users"].kinds)
        self.assertEqual(len(read["users"].records), 2)

    def test_fields_missing_from_the_copy_are_reported_not_fatal(self) -> None:
        cfgs = script.configs(SimpleNamespace(**{**vars(ALL_SETTINGS), "USERS_START_DATE_FIELD": "Start Date"}))
        read = script.read_side(FakeSource(direct_tables()), cfgs["direct"])
        self.assertEqual(read["users"].not_read["start_date"], "not in the table")
        self.assertEqual(read["users"].not_read["USERS_BIO_FIELD"], "setting blank")

    def test_the_source_setting_is_ignored(self) -> None:
        cfgs = script.configs(SimpleNamespace(**{**vars(ALL_SETTINGS), "AIRTABLE_SYNC_SOURCE": "middleware"}))
        self.assertEqual(cfgs["direct"].source, "airtable")
        self.assertEqual(cfgs["middleware"].source, "middleware")


class TestMain(unittest.TestCase):
    def run_main(self, settings, sources=None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        sources = sources or {"airtable": FakeSource(direct_tables()), "middleware": FakeSource(mw_tables())}
        with mock.patch("app.config.get_settings", return_value=settings), mock.patch.object(
            script.airtable_reader, "make_source", side_effect=lambda cfg: sources[cfg.source]
        ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = script.main([])
        return code, out.getvalue(), err.getvalue()

    def test_prints_the_report_and_never_a_key(self) -> None:
        code, out, err = self.run_main(ALL_SETTINGS)
        self.assertEqual(code, 0, err)
        self.assertIn("== Users (users)", out)
        for secret in (MW_KEY, PAT, *SECRET_VALUES):
            self.assertNotIn(secret, out + err)

    def test_env_file_is_read_instead_of_dot_env(self) -> None:
        seen = []
        sources = {"airtable": FakeSource(direct_tables()), "middleware": FakeSource(mw_tables())}
        out = io.StringIO()
        with mock.patch("app.config.Settings", side_effect=lambda **kw: seen.append(kw) or ALL_SETTINGS), mock.patch(
            "app.config.get_settings", side_effect=AssertionError(".env read")
        ), mock.patch.object(script.airtable_reader, "make_source", side_effect=lambda cfg: sources[cfg.source]), contextlib.redirect_stdout(out):
            code = script.main(["--env-file", "local.env"])
        self.assertEqual(code, 0)
        self.assertEqual(seen, [{"_env_file": "local.env"}])

    def test_a_missing_middleware_setting_exits_1(self) -> None:
        code, out, err = self.run_main(SimpleNamespace(**{**vars(ALL_SETTINGS), "AIRTABLE_MIDDLEWARE_API_KEY": ""}))
        self.assertEqual(code, 1)
        self.assertIn("AIRTABLE_MIDDLEWARE_API_KEY", err)

    def test_a_failed_read_exits_2_without_the_key(self) -> None:
        from app.services.airtable_sync.airtable_reader import AirtableReadError

        failing = FakeSource(mw_tables(), fail_on=("records", "users"), error=AirtableReadError("The middleware refused the Hub's API key (HTTP 401) while reading /users."))
        code, out, err = self.run_main(ALL_SETTINGS, {"airtable": FakeSource(direct_tables()), "middleware": failing})
        self.assertEqual(code, 2)
        self.assertIn("The middleware read failed", err)
        self.assertNotIn(MW_KEY, out + err)


if __name__ == "__main__":
    unittest.main()
