"""FI-1 of plan_airtable_field_ids_2026-11-26.md: the field list cache (§4.2),
the resolver, `relabel_rows` and `translate_names` (§4.3, §4.5). Nothing reads
by ID yet; these are the pure helpers and the service's cache methods.

Airtable is never called: the service tests patch `pyairtable.Api` with the
fake from `test_airtable_widget_cache`, and use its in-memory cache.
"""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from requests import Response
from requests.exceptions import HTTPError, RequestException

from app.helpers.airtable_field_ids import (
    FIELD_REFERENCE_KEYS,
    ROLE_COLUMN,
    ROLE_COUNT,
    ROLE_DRILLDOWN_DETAIL,
    ROLE_DRILLDOWN_TITLE,
    ROLE_FILTER,
    ROLE_GROUP,
    ROLE_GROUP_FIELD,
    ROLE_PERSONALIZE,
    ROLE_PROGRAM,
    ROLE_SORT,
    ROLE_SUM,
    FieldInfo,
    FieldList,
    field_references,
    relabel_rows,
    resolve_settings,
    stored_current_names,
    translate_names,
)
# Imported as a module, not by class name: a TestCase class imported here
# would run again as part of this module.
from tests import test_airtable_widget_cache as _widget_cache_tests

make_fake_api_class = _widget_cache_tests.make_fake_api_class

from app.services.airtable_service import AirtableService  # noqa: E402


def _list(**fields: str) -> FieldList:
    """`FieldList` from `name=id` pairs (table order)."""
    return FieldList(FieldInfo(id=fid, name=name) for name, fid in fields.items())


def _fl(pairs: list[tuple[str, str]]) -> FieldList:
    """`FieldList` from `(id, name)` pairs, for names that aren't identifiers."""
    return FieldList(FieldInfo(id=fid, name=name) for fid, name in pairs)


def _table_settings() -> dict:
    """A Table using every reference a Table can hold."""
    return {
        "title": "Grants",
        "sourceUrl": "https://airtable.com/appX/tblY",
        "selectedColumns": ["Name", "Status", "Amount"],
        "defaultSort": {"field": "Amount", "direction": "desc"},
        "defaultGroup": {"field": "Status", "direction": "asc"},
        "personalizeEnabled": True,
        "personalizeColumn": "Email",
        "programFilterEnabled": True,
        "programFilterColumn": "Program",
        "filters": {
            "type": "group",
            "id": "root",
            "conjunction": "and",
            "items": [
                {"type": "condition", "id": "c1", "field": "Status", "operator": "eq", "value": "Active"},
                {
                    "type": "group",
                    "id": "g1",
                    "conjunction": "or",
                    "items": [
                        {"type": "condition", "id": "c2", "field": "Amount", "operator": "gt", "value": 5},
                        {"id": "c3", "field": "Name", "operator": "contains", "value": "x"},
                    ],
                },
            ],
        },
    }


# ══════════════════════════════════════════════════════════════════════
#   FieldList
# ══════════════════════════════════════════════════════════════════════


class FieldListTests(unittest.TestCase):
    def test_lookups_both_ways(self) -> None:
        fl = _list(Name="fldA", Status="fldB")
        self.assertEqual(fl.name_of("fldB"), "Status")
        self.assertEqual(fl.id_of("Name"), "fldA")
        self.assertIsNone(fl.name_of("fldZ"))
        self.assertIsNone(fl.id_of("Nope"))
        self.assertTrue(fl.has_id("fldA"))
        self.assertEqual(len(fl), 2)

    def test_from_schema_fields_reads_types_and_result_types(self) -> None:
        schema = [
            SimpleNamespace(id="fldA", name="Name", type="singleLineText", options=None),
            SimpleNamespace(
                id="fldB", name="F", type="formula",
                options=SimpleNamespace(result=SimpleNamespace(type="number")),
            ),
            SimpleNamespace(
                id="fldC", name="L", type="multipleLookupValues",
                options={"result": {"type": "singleSelect"}},
            ),
            # Only some test fakes lack an id: left out.
            SimpleNamespace(name="NoId", type="url"),
        ]
        fl = FieldList.from_schema_fields(schema)
        self.assertEqual(
            [(f.id, f.name, f.type, f.result_type) for f in fl.fields],
            [
                ("fldA", "Name", "singleLineText", None),
                ("fldB", "F", "formula", "number"),
                ("fldC", "L", "multipleLookupValues", "singleSelect"),
            ],
        )

    def test_real_pyairtable_schema_models(self) -> None:
        from pyairtable.models.schema import parse_field_schema

        fields = [
            parse_field_schema({"id": "fldA", "name": "Name", "type": "singleLineText"}),
            parse_field_schema({
                "id": "fldB", "name": "Num", "type": "formula",
                "options": {"isValid": True, "formula": "LEN({fldA})",
                            "referencedFieldIds": ["fldA"],
                            "result": {"type": "number", "options": {"precision": 0}}},
            }),
        ]
        fl = FieldList.from_schema_fields(fields)
        self.assertEqual(fl.name_of("fldB"), "Num")
        self.assertEqual(fl.fields[1].result_type, "number")
        self.assertEqual(fl.fields[0].type, "singleLineText")

    def test_cache_round_trip_keeps_order(self) -> None:
        fl = FieldList([
            FieldInfo("fldB", "B", "number"),
            FieldInfo("fldA", "A", "formula", "singleLineText"),
        ])
        again = FieldList.from_cache(fl.to_cache())
        self.assertIsNotNone(again)
        self.assertEqual(again.fields, fl.fields)

    def test_from_cache_rejects_other_shapes(self) -> None:
        self.assertIsNone(FieldList.from_cache({"Website": "url"}))
        self.assertIsNone(FieldList.from_cache(["fldA"]))
        self.assertIsNone(FieldList.from_cache(None))

    def test_read_at_survives_the_cache_as_an_iso_string(self) -> None:
        when = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        fl = FieldList([FieldInfo("fldA", "A")], read_at=when)
        self.assertEqual(fl.read_at, when)
        again = FieldList.from_cache(fl.to_cache(), read_at=when.isoformat())
        self.assertEqual(again.read_at, when)

    def test_read_at_unknown_or_unreadable_is_none(self) -> None:
        self.assertIsNone(FieldList([FieldInfo("fldA", "A")]).read_at)
        for bad in (None, "not a time", 5, {}):
            with self.subTest(bad=bad):
                self.assertIsNone(FieldList.from_cache([], read_at=bad).read_at)

    def test_duplicate_id_keeps_the_first(self) -> None:
        fl = FieldList([FieldInfo("fldA", "One"), FieldInfo("fldA", "Two")])
        self.assertEqual(fl.name_of("fldA"), "One")
        self.assertEqual(len(fl), 1)


# ══════════════════════════════════════════════════════════════════════
#   Reference inventory (§3)
# ══════════════════════════════════════════════════════════════════════


class FieldReferenceTests(unittest.TestCase):
    def test_reference_keys_match_plan_section_3(self) -> None:
        self.assertEqual(
            set(FIELD_REFERENCE_KEYS),
            {
                "filters", "personalizeColumn", "programFilterColumn",
                "selectedColumns", "defaultSort", "defaultGroup",
                "sumField", "countField", "drilldownTitleField", "drilldownFields",
                "groupField",
            },
        )

    def test_table_references_in_document_order(self) -> None:
        refs = field_references(_table_settings())
        self.assertEqual(
            [(r.name, r.role) for r in refs],
            [
                ("Status", ROLE_FILTER),
                ("Amount", ROLE_FILTER),
                ("Name", ROLE_FILTER),
                ("Email", ROLE_PERSONALIZE),
                ("Program", ROLE_PROGRAM),
                ("Amount", ROLE_SORT),
                ("Status", ROLE_GROUP),
                ("Name", ROLE_COLUMN),
                ("Status", ROLE_COLUMN),
                ("Amount", ROLE_COLUMN),
            ],
        )

    def test_metric_and_chart_references(self) -> None:
        settings = {
            "aggregation": "sum",
            "sumField": "Amount",
            "countField": "Org",
            "groupField": "Status",
            "drilldownTitleField": "Name",
            "drilldownFields": ["Owner", "Notes"],
            "filters": [{"field": "Status", "operator": "eq", "value": "A"}],
        }
        self.assertEqual(
            [(r.name, r.role) for r in field_references(settings)],
            [
                ("Status", ROLE_FILTER),
                ("Amount", ROLE_SUM),
                ("Org", ROLE_COUNT),
                ("Status", ROLE_GROUP_FIELD),
                ("Name", ROLE_DRILLDOWN_TITLE),
                ("Owner", ROLE_DRILLDOWN_DETAIL),
                ("Notes", ROLE_DRILLDOWN_DETAIL),
            ],
        )

    def test_blank_and_malformed_values_are_not_references(self) -> None:
        settings = {
            "sumField": "  ",
            "countField": None,
            "groupField": 3,
            "defaultSort": {"field": "", "direction": "asc"},
            "defaultGroup": "Status",
            "selectedColumns": ["", None, "A"],
            "filters": [
                {"field": ""},
                "junk",
                {"type": "weird", "field": "X"},
                {"type": "group", "conjunction": "and", "items": [{"field": "B"}]},
            ],
        }
        self.assertEqual([r.name for r in field_references(settings)], ["B", "A"])


# ══════════════════════════════════════════════════════════════════════
#   resolve_settings (§4.3)
# ══════════════════════════════════════════════════════════════════════


class ResolveSettingsTests(unittest.TestCase):
    FULL_MAP = {
        "Name": "fldName", "Status": "fldStatus", "Amount": "fldAmount",
        "Email": "fldEmail", "Program": "fldProgram",
    }

    def _list(self, **renamed: str) -> FieldList:
        names = {fid: name for name, fid in self.FULL_MAP.items()}
        for fid, new in renamed.items():
            names[fid] = new
        return _fl(list(names.items()))

    def test_no_field_list_changes_nothing(self) -> None:
        settings = _table_settings()
        result = resolve_settings(settings, {"Name": "fldName"}, None)
        self.assertEqual(result.settings, settings)
        self.assertIsNot(result.settings, settings)
        self.assertEqual(result.field_ids, {"Name": "fldName"})
        self.assertEqual(result.renames, {})
        self.assertEqual(result.missing, [])
        self.assertFalse(result.changed)

    def test_unmapped_names_fill_the_map(self) -> None:
        settings = _table_settings()
        result = resolve_settings(settings, None, self._list())
        self.assertEqual(result.settings, settings)
        self.assertEqual(result.field_ids, self.FULL_MAP)
        self.assertEqual(result.renames, {})
        self.assertEqual(result.missing, [])
        self.assertTrue(result.map_changed)
        self.assertTrue(result.changed)

    def test_complete_map_and_no_rename_is_unchanged(self) -> None:
        result = resolve_settings(_table_settings(), self.FULL_MAP, self._list())
        self.assertFalse(result.changed)
        self.assertEqual(result.field_ids, self.FULL_MAP)

    def test_rename_rewrites_every_reference_and_nothing_else(self) -> None:
        settings = _table_settings()
        before = copy.deepcopy(settings)
        result = resolve_settings(
            settings, self.FULL_MAP, self._list(fldStatus="State", fldAmount="Total")
        )
        self.assertEqual(settings, before, "input must not be mutated")
        self.assertEqual(result.renames, {"Status": "State", "Amount": "Total"})
        expected = copy.deepcopy(before)
        expected["selectedColumns"] = ["Name", "State", "Total"]
        expected["defaultSort"]["field"] = "Total"
        expected["defaultGroup"]["field"] = "State"
        expected["filters"]["items"][0]["field"] = "State"
        expected["filters"]["items"][1]["items"][0]["field"] = "Total"
        self.assertEqual(result.settings, expected)
        # Current names added; old names kept as aliases.
        self.assertEqual(
            result.field_ids,
            {**self.FULL_MAP, "State": "fldStatus", "Total": "fldAmount"},
        )
        self.assertTrue(result.changed)

    def test_email_and_program_columns_follow_their_ids(self) -> None:
        result = resolve_settings(
            _table_settings(), self.FULL_MAP,
            self._list(fldEmail="Owner Email", fldProgram="Program Area"),
        )
        self.assertEqual(result.settings["personalizeColumn"], "Owner Email")
        self.assertEqual(result.settings["programFilterColumn"], "Program Area")

    def test_name_reuse_follows_the_original_field(self) -> None:
        # "Status" renamed to "State", and a NEW field took the name "Status".
        fl = _fl([
            ("fldName", "Name"), ("fldStatus", "State"), ("fldNew", "Status"),
            ("fldAmount", "Amount"), ("fldEmail", "Email"), ("fldProgram", "Program"),
        ])
        result = resolve_settings(_table_settings(), self.FULL_MAP, fl)
        self.assertEqual(result.renames, {"Status": "State"})
        self.assertIn("State", result.settings["selectedColumns"])
        self.assertNotIn("fldNew", result.field_ids.values())
        # The alias stays: no referenced field's current name took it (the
        # new "Status" isn't referenced), so a stale save still resolves.
        self.assertEqual(result.field_ids["Status"], "fldStatus")

    def test_alias_resolves_a_stale_reference(self) -> None:
        # Map after an earlier rename: both names point at fldStatus.
        stored_map = {**self.FULL_MAP, "State": "fldStatus"}
        stale = {"sumField": "Status", "aggregation": "sum"}
        result = resolve_settings(stale, stored_map, self._list(fldStatus="State"))
        self.assertEqual(result.settings["sumField"], "State")
        self.assertEqual(result.renames, {"Status": "State"})

    def test_alias_dropped_when_a_referenced_field_takes_the_name(self) -> None:
        # fldA was "Status", renamed "State"; fldB (also referenced) is now
        # named "Status". The current name wins over the alias.
        stored_map = {"Status": "fldA", "Stage": "fldB"}
        fl = _fl([("fldA", "State"), ("fldB", "Status")])
        settings = {"selectedColumns": ["Status", "Stage"]}
        result = resolve_settings(settings, stored_map, fl)
        self.assertEqual(result.settings["selectedColumns"], ["State", "Status"])
        self.assertEqual(result.field_ids, {"State": "fldA", "Status": "fldB", "Stage": "fldB"})

    def test_entries_for_unused_ids_are_dropped(self) -> None:
        stored_map = {**self.FULL_MAP, "Old Column": "fldGone"}
        result = resolve_settings(_table_settings(), stored_map, self._list())
        self.assertNotIn("Old Column", result.field_ids)
        self.assertTrue(result.map_changed)

    def test_deleted_mapped_field_is_missing_with_its_role(self) -> None:
        names = {fid: name for name, fid in self.FULL_MAP.items() if fid != "fldStatus"}
        result = resolve_settings(_table_settings(), self.FULL_MAP, _fl(list(names.items())))
        self.assertEqual(
            [(m.name, m.role, m.field_id) for m in result.missing],
            [
                ("Status", ROLE_FILTER, "fldStatus"),
                ("Status", ROLE_GROUP, "fldStatus"),
                ("Status", ROLE_COLUMN, "fldStatus"),
            ],
        )
        # Left as saved, and the entry is kept so it stays reported.
        self.assertIn("Status", result.settings["selectedColumns"])
        self.assertEqual(result.field_ids["Status"], "fldStatus")
        self.assertEqual(result.renames, {})

    def test_unmapped_missing_name_has_no_id(self) -> None:
        result = resolve_settings({"groupField": "Ghost"}, None, _list(Name="fldA"))
        self.assertEqual(len(result.missing), 1)
        self.assertEqual(result.missing[0].field_id, None)
        self.assertEqual(result.missing[0].role, ROLE_GROUP_FIELD)
        self.assertEqual(result.field_ids, {})
        self.assertFalse(result.changed)

    def test_missing_active_flags(self) -> None:
        fl = _list(Name="fldA")
        cases = [
            ({"personalizeEnabled": False, "personalizeColumn": "E"}, False),
            ({"personalizeEnabled": True, "personalizeColumn": "E"}, True),
            ({"programFilterEnabled": False, "programFilterColumn": "P"}, False),
            ({"programFilterEnabled": True, "programFilterColumn": "P"}, True),
            ({"aggregation": "count", "sumField": "S"}, False),
            ({"aggregation": "sum", "sumField": "S"}, True),
            # The count field is only read for Count with a dedupe flag on.
            ({"countField": "C"}, False),
            ({"countField": "C", "countDistinct": True}, True),  # no aggregation = count
            ({"countField": "C", "countIgnoreEmpty": True}, True),
            ({"aggregation": "count", "countField": "C", "countDistinct": False}, False),
            ({"aggregation": "sum", "countField": "C", "countDistinct": True}, False),
            ({"drilldownTitleField": "T"}, False),
            ({"clickAction": "modal", "drilldownTitleField": "T"}, True),
            ({"filters": [{"field": "F", "operator": "eq", "value": 1}]}, True),
        ]
        for settings, active in cases:
            with self.subTest(settings=settings):
                result = resolve_settings(settings, None, fl)
                self.assertEqual([m.active for m in result.missing], [active])

    def test_chart_count_field_equal_to_the_group_field_is_inactive(self) -> None:
        # `_chart_count_field` ignores a count field that is the group field.
        settings = {"groupField": "G", "countField": " G ", "countDistinct": True}
        result = resolve_settings(settings, None, _list(Name="fldA"))
        self.assertEqual(
            {(m.role, m.active) for m in result.missing},
            {(ROLE_GROUP_FIELD, True), (ROLE_COUNT, False)},
        )
        other = {"groupField": "G", "countField": "C", "countDistinct": True}
        result = resolve_settings(other, None, _list(G="fldG"))
        self.assertEqual([(m.role, m.active) for m in result.missing], [(ROLE_COUNT, True)])

    def test_detail_fields_need_the_click_through_and_a_title(self) -> None:
        fl = _list(Title="fldT")
        cases = [
            ({"drilldownFields": ["D"]}, False),
            ({"clickAction": "modal", "drilldownFields": ["D"]}, False),
            ({"clickAction": "modal", "drilldownTitleField": "  ", "drilldownFields": ["D"]}, False),
            ({"clickAction": "modal", "drilldownTitleField": "Title", "drilldownFields": ["D"]}, True),
        ]
        for settings, active in cases:
            with self.subTest(settings=settings):
                result = resolve_settings(settings, None, fl)
                self.assertEqual(
                    [(m.role, m.active) for m in result.missing],
                    [(ROLE_DRILLDOWN_DETAIL, active)],
                )

    def test_filter_rows_the_compiler_drops_are_inactive(self) -> None:
        fl = _list(Name="fldA")

        def cond(**extra):
            return {"field": "Gone", "operator": "eq", "value": "x", **extra}

        def nested(levels: int, leaf: dict) -> dict:
            node: dict = leaf
            for _ in range(levels):
                node = {"type": "group", "conjunction": "and", "items": [node]}
            return node

        cases = [
            ("kept: flat list", [cond()], True),
            ("kept: root group", nested(1, cond()), True),
            ("kept: deepest allowed group", nested(3, cond()), True),
            ("kept: no value needed", [cond(operator="is_empty", value="")], True),
            ("kept: fails the read (not a number)", [cond(operator="gt", value="abc")], True),
            ("dropped: unknown operator", [cond(operator="between")], False),
            ("dropped: eq with no value", [cond(value="")], False),
            ("dropped: neq with an empty list", [cond(operator="neq", value=[])], False),
            ("dropped: nested too deep", nested(4, cond()), False),
            (
                "dropped: unknown conjunction",
                {"type": "group", "conjunction": "xor", "items": [cond()]},
                False,
            ),
            (
                "dropped: under a group with an unknown conjunction",
                {"type": "group", "conjunction": "and", "items": [
                    {"type": "group", "conjunction": "", "items": [cond()]},
                ]},
                False,
            ),
            ("dropped: root is a bare condition", cond(), False),
        ]
        for label, filters, active in cases:
            with self.subTest(label):
                result = resolve_settings({"filters": filters}, None, fl)
                self.assertEqual([(m.name, m.active) for m in result.missing], [("Gone", active)])

    def test_filter_in_use_agrees_with_the_compiler(self) -> None:
        # The same trees through the real compiler: a clause exactly when the
        # resolver calls the row in use (the rejected one raises instead).
        from app.helpers import airtable_formulas as af

        fl = _list(Name="fldA")
        trees = [
            [{"field": "Gone", "operator": "eq", "value": "x"}],
            [{"field": "Gone", "operator": "between", "value": "x"}],
            [{"field": "Gone", "operator": "eq", "value": ""}],
            {"type": "group", "conjunction": "xor", "items": [
                {"field": "Gone", "operator": "eq", "value": "x"},
            ]},
            {"field": "Gone", "operator": "eq", "value": "x"},
        ]
        for tree in trees:
            with self.subTest(tree=tree):
                compiled = af.widget_filters_clause(tree) is not None
                result = resolve_settings({"filters": tree}, None, fl)
                self.assertEqual([m.active for m in result.missing], [compiled])

    def test_conditions_past_the_compiler_limit_are_inactive(self) -> None:
        from app.helpers.airtable_formulas import MAX_FILTER_CONDITIONS

        filters = [
            {"field": f"F{i}", "operator": "eq", "value": "x"}
            for i in range(MAX_FILTER_CONDITIONS + 2)
        ]
        # A row with no field still spends the compiler's budget.
        filters.insert(0, {"field": "", "operator": "eq", "value": "x"})
        result = resolve_settings({"filters": filters}, None, _list(Name="fldA"))
        active = [m.name for m in result.missing if m.active]
        inactive = [m.name for m in result.missing if not m.active]
        self.assertEqual(len(active), MAX_FILTER_CONDITIONS - 1)
        self.assertEqual(
            inactive,
            [f"F{i}" for i in range(MAX_FILTER_CONDITIONS - 1, MAX_FILTER_CONDITIONS + 2)],
        )

    def test_dropped_filter_rows_are_still_renamed(self) -> None:
        settings = {"filters": [{"field": "Status", "operator": "between", "value": 1}]}
        result = resolve_settings(settings, {"Status": "fldS"}, _fl([("fldS", "State")]))
        self.assertEqual(result.settings["filters"][0]["field"], "State")
        self.assertEqual(result.renames, {"Status": "State"})

    def test_padded_name_resolves_through_the_list(self) -> None:
        # Readers strip these names today, so padding is not "deleted".
        settings = {
            "aggregation": "count", "countDistinct": True, "countField": " Org ",
            "groupField": "Status ",
            "filters": [{"field": " Status", "operator": "eq", "value": "A"}],
        }
        result = resolve_settings(settings, None, _list(Org="fldO", Status="fldS"))
        self.assertEqual(result.missing, [])
        self.assertEqual(result.settings["countField"], "Org")
        self.assertEqual(result.settings["groupField"], "Status")
        self.assertEqual(result.settings["filters"][0]["field"], "Status")
        self.assertEqual(result.field_ids, {"Org": "fldO", "Status": "fldS"})
        self.assertEqual(
            result.renames, {" Org ": "Org", "Status ": "Status", " Status": "Status"}
        )
        self.assertTrue(result.changed)

    def test_padded_name_resolves_through_the_map_first(self) -> None:
        # "Status" is an alias of fldOld (renamed "State"); a NEW field took
        # "Status". The padded stale name still follows the map (F6).
        fl = _fl([("fldOld", "State"), ("fldNew", "Status")])
        result = resolve_settings({"sumField": " Status "}, {"Status": "fldOld"}, fl)
        self.assertEqual(result.settings["sumField"], "State")
        self.assertNotIn("fldNew", result.field_ids.values())

    def test_exact_name_wins_over_the_stripped_one(self) -> None:
        fl = _fl([("fldA", "Status"), ("fldB", " Status")])
        result = resolve_settings({"selectedColumns": [" Status"]}, None, fl)
        self.assertEqual(result.field_ids, {" Status": "fldB"})
        self.assertEqual(result.renames, {})

    def test_padded_name_of_a_gone_field_is_still_missing(self) -> None:
        result = resolve_settings({"groupField": " Ghost "}, None, _list(Name="fldA"))
        self.assertEqual([(m.name, m.field_id) for m in result.missing], [(" Ghost ", None)])
        self.assertEqual(result.settings["groupField"], " Ghost ")

    def test_rename_collision_in_a_list_collapses(self) -> None:
        # An alias and the current name of the same field in one list.
        stored_map = {"Status": "fldS", "State": "fldS"}
        fl = _fl([("fldS", "State")])
        result = resolve_settings({"drilldownFields": ["Status", "State"]}, stored_map, fl)
        self.assertEqual(result.settings["drilldownFields"], ["State"])
        result = resolve_settings({"drilldownFields": ["State", "Status"]}, stored_map, fl)
        self.assertEqual(result.settings["drilldownFields"], ["State"])

    def test_saved_duplicate_stays_as_saved(self) -> None:
        result = resolve_settings({"selectedColumns": ["A", "A"]}, None, _list(A="fldA"))
        self.assertEqual(result.settings["selectedColumns"], ["A", "A"])

    def test_bad_map_entries_are_ignored(self) -> None:
        stored_map = {"Name": "", "": "fldX", "Status": None, "Amount": 5}
        result = resolve_settings({"selectedColumns": ["Name"]}, stored_map, _list(Name="fldName"))
        self.assertEqual(result.field_ids, {"Name": "fldName"})

    def test_legacy_flat_filter_list(self) -> None:
        settings = {"filters": [{"field": "Status", "operator": "eq", "value": "A"}]}
        result = resolve_settings(settings, {"Status": "fldS"}, _fl([("fldS", "State")]))
        self.assertEqual(result.settings["filters"], [{"field": "State", "operator": "eq", "value": "A"}])

    def test_unrelated_settings_untouched(self) -> None:
        settings = {"title": "Status", "note": "Amount", "aggregation": "sum", "sumField": "Amount"}
        result = resolve_settings(settings, {"Amount": "fldA"}, _fl([("fldA", "Total")]))
        self.assertEqual(result.settings, {**settings, "sumField": "Total"})


# ══════════════════════════════════════════════════════════════════════
#   relabel_rows (F8)
# ══════════════════════════════════════════════════════════════════════


class RelabelRowsTests(unittest.TestCase):
    def test_rows_get_current_names_and_unknown_ids_are_reported(self) -> None:
        rows = [
            {"id": "rec1", "createdTime": "t", "fields": {"fldA": "x", "fldB": 2}},
            {"id": "rec2", "fields": {"fldA": "y", "fldNew": "?"}},
            {"id": "rec3"},
        ]
        before = copy.deepcopy(rows)
        out, unknown = relabel_rows(rows, _fl([("fldA", "Name"), ("fldB", "Total")]))
        self.assertEqual(rows, before)
        self.assertEqual(
            out,
            [
                {"id": "rec1", "createdTime": "t", "fields": {"Name": "x", "Total": 2}},
                {"id": "rec2", "fields": {"Name": "y"}},
                {"id": "rec3"},
            ],
        )
        self.assertEqual(unknown, {"fldNew"})

    def test_a_rename_needs_only_a_new_list(self) -> None:
        rows = [{"id": "rec1", "fields": {"fldA": "x"}}]
        out, _ = relabel_rows(rows, _fl([("fldA", "Renamed")]))
        self.assertEqual(out[0]["fields"], {"Renamed": "x"})


# ══════════════════════════════════════════════════════════════════════
#   translate_names (F12)
# ══════════════════════════════════════════════════════════════════════


class TranslateNamesTests(unittest.TestCase):
    # The server renamed Status → State; the map keeps Status as an alias.
    STORED_MAP = {"Name": "fldName", "Status": "fldStatus", "State": "fldStatus"}

    def _stored(self) -> dict:
        return {"selectedColumns": ["Name", "State"], "defaultGroup": {"field": "State", "direction": "asc"}}

    def test_stored_current_names(self) -> None:
        self.assertEqual(
            stored_current_names(self._stored(), self.STORED_MAP),
            {"fldName": "Name", "fldStatus": "State"},
        )

    def test_old_tab_writes_the_current_name(self) -> None:
        incoming = {
            "selectedColumns": ["Name", "Status"],
            "defaultGroup": {"field": "Status", "direction": "asc"},
            "filters": [{"field": "Status", "operator": "eq", "value": "A"}],
            "title": "Status",
        }
        current = stored_current_names(self._stored(), self.STORED_MAP)
        out, translated = translate_names(incoming, self.STORED_MAP, current)
        self.assertEqual(translated, {"Status": "State"})
        self.assertEqual(out["selectedColumns"], ["Name", "State"])
        self.assertEqual(out["defaultGroup"]["field"], "State")
        self.assertEqual(out["filters"][0]["field"], "State")
        self.assertEqual(out["title"], "Status")
        self.assertEqual(incoming["selectedColumns"], ["Name", "Status"], "input must not be mutated")

    def test_current_save_is_unchanged(self) -> None:
        stored = self._stored()
        current = stored_current_names(stored, self.STORED_MAP)
        out, translated = translate_names(stored, self.STORED_MAP, current)
        self.assertEqual(out, stored)
        self.assertEqual(translated, {})

    def test_unmapped_names_and_unused_ids_left_as_sent(self) -> None:
        current = {"fldName": "Name"}  # stored settings no longer use fldStatus
        out, translated = translate_names(
            {"selectedColumns": ["Status", "Brand New"]}, self.STORED_MAP, current
        )
        self.assertEqual(out["selectedColumns"], ["Status", "Brand New"])
        self.assertEqual(translated, {})

    def test_a_pick_of_another_id_is_left_for_verification(self) -> None:
        # The editor picked the NEW field now called "Status" (fldNew).
        current = stored_current_names(self._stored(), self.STORED_MAP)
        out, translated = translate_names(
            {"sumField": "Status"}, self.STORED_MAP, current, picks={"Status": "fldNew"}
        )
        self.assertEqual(out["sumField"], "Status")
        self.assertEqual(translated, {})

    def test_a_pick_of_the_same_id_still_translates(self) -> None:
        current = stored_current_names(self._stored(), self.STORED_MAP)
        out, _ = translate_names(
            {"sumField": "Status"}, self.STORED_MAP, current, picks={"Status": "fldStatus"}
        )
        self.assertEqual(out["sumField"], "State")

    def test_padded_stale_name_is_translated(self) -> None:
        current = stored_current_names(self._stored(), self.STORED_MAP)
        out, translated = translate_names({"sumField": " Status "}, self.STORED_MAP, current)
        self.assertEqual(out["sumField"], "State")
        self.assertEqual(translated, {" Status ": "State"})

    def test_stored_current_names_reads_a_padded_stored_name(self) -> None:
        self.assertEqual(
            stored_current_names({"groupField": "State "}, self.STORED_MAP),
            {"fldStatus": "State "},
        )

    def test_no_map_is_a_copy(self) -> None:
        incoming = {"selectedColumns": ["A"]}
        out, translated = translate_names(incoming, None, {})
        self.assertEqual(out, incoming)
        self.assertIsNot(out, incoming)
        self.assertEqual(translated, {})


# ══════════════════════════════════════════════════════════════════════
#   Service: field list cache (§4.2)
# ══════════════════════════════════════════════════════════════════════


def _schema_api(fields: list[SimpleNamespace] | None = None, *, error: Exception | None = None, calls=None):
    """`pyairtable.Api` stand-in serving `.base(id).schema().table(id)`."""

    base_cls = make_fake_api_class([])

    class _Api(base_cls):  # type: ignore[misc, valid-type]
        def base(self, base_id):
            if calls is not None:
                calls.append(base_id)
            if error is not None:
                raise error
            table = SimpleNamespace(fields=list(fields or []))
            return SimpleNamespace(schema=lambda: SimpleNamespace(table=lambda _tid: table))

    return _Api


def _http_error(status_code: int) -> HTTPError:
    response = Response()
    response.status_code = status_code
    return HTTPError(f"{status_code}", response=response)


SCHEMA = [
    SimpleNamespace(id="fldA", name="Website", type="url", options=None),
    SimpleNamespace(id="fldB", name="Status", type="singleSelect", options=None),
    SimpleNamespace(
        id="fldC", name="Score", type="formula",
        options=SimpleNamespace(result=SimpleNamespace(type="number")),
    ),
]
IDS = dict(base_id="appFAKE00000000AA", table_id="tblFAKE00000000BB", api_key="pat")


class FieldListCacheServiceTests(unittest.IsolatedAsyncioTestCase):
    _patched = _widget_cache_tests.WidgetCacheServiceTests._patched

    def _key(self, cache) -> str:
        return cache.build_key(
            "widget_schema", {"base_id": IDS["base_id"], "table_id": IDS["table_id"]}
        )

    async def test_refresh_writes_the_full_list_and_the_hints(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)), cache_patch:
            service = AirtableService(settings)
            fl, status = await service.refresh_field_list(**IDS)
        self.assertEqual(status, "ok")
        self.assertEqual(fl.name_of("fldC"), "Score")
        entry = cache.store[self._key(cache)]
        self.assertEqual(entry["field_list_v"], 1)
        self.assertEqual(entry["read_at"], fl.read_at.isoformat())
        self.assertEqual(entry["hints"], {"Website": "url", "Status": "select"})
        self.assertEqual(
            entry["fields"],
            [
                {"id": "fldA", "name": "Website", "type": "url", "result_type": None},
                {"id": "fldB", "name": "Status", "type": "singleSelect", "result_type": None},
                {"id": "fldC", "name": "Score", "type": "formula", "result_type": "number"},
            ],
        )

    async def test_hints_paths_unchanged_on_the_new_entry(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)), cache_patch:
            service = AirtableService(settings)
            hints, names, available, _prog = await service.fetch_table_field_hints_with_status(**IDS)
            self.assertEqual(hints, {"Website": "url", "Status": "select"})
            self.assertEqual(names, ["Website", "Status", "Score"])
            self.assertTrue(available)

            def _boom(*a, **k):
                raise AssertionError("must be served from the cache")

            with mock.patch("app.services.airtable_service.Api", _boom):
                served = await service.fetch_table_field_hints(**IDS)
        self.assertEqual(served, {"Website": "url", "Status": "select"})

    async def test_legacy_hints_entry_still_serves_hints(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        cache.store[self._key(cache)] = {"Website": "url"}  # written before FI-1
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)), cache_patch:
            service = AirtableService(settings)
            hints = await service.fetch_table_field_hints(**IDS)
        self.assertEqual(hints, {"Website": "url"})

    async def test_get_field_list_uses_the_cache(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        calls: list = []
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)), cache_patch:
            service = AirtableService(settings)
            first, s1 = await service.get_field_list(**IDS)
            second, s2 = await service.get_field_list(**IDS)
        self.assertEqual((s1, s2), ("ok", "ok"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(first.fields, second.fields)

    async def test_get_field_list_reads_live_over_a_legacy_entry(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        cache.store[self._key(cache)] = {"Website": "url"}
        calls: list = []
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)), cache_patch:
            service = AirtableService(settings)
            fl, status = await service.get_field_list(**IDS)
        self.assertEqual(status, "ok")
        self.assertEqual(len(calls), 1)
        self.assertEqual(fl.id_of("Status"), "fldB")
        self.assertEqual(cache.store[self._key(cache)]["field_list_v"], 1)

    async def test_read_at_is_the_time_of_the_read_and_survives_the_cache(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        before = datetime.now(timezone.utc)
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)), cache_patch:
            service = AirtableService(settings)
            fresh, _ = await service.refresh_field_list(**IDS)
            cached, _ = await service.get_field_list(**IDS)
        after = datetime.now(timezone.utc)
        self.assertIsNotNone(fresh.read_at.tzinfo)
        self.assertTrue(before <= fresh.read_at <= after)
        # A cache hit reports when the list was READ, not when it was served.
        self.assertEqual(cached.read_at, fresh.read_at)

    async def test_a_later_refresh_moves_read_at_forward(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)), cache_patch:
            service = AirtableService(settings)
            first, _ = await service.refresh_field_list(**IDS)
            cache.store[self._key(cache)]["read_at"] = (
                first.read_at - timedelta(hours=2)
            ).isoformat()
            old, _ = await service.get_field_list(**IDS)
            second, _ = await service.refresh_field_list(**IDS)
        self.assertEqual(old.read_at, first.read_at - timedelta(hours=2))
        self.assertGreater(second.read_at, old.read_at)

    async def test_entry_without_read_at_still_serves_the_list(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)), cache_patch:
            service = AirtableService(settings)
            await service.refresh_field_list(**IDS)
            del cache.store[self._key(cache)]["read_at"]

            def _boom(*a, **k):
                raise AssertionError("must be served from the cache")

            with mock.patch("app.services.airtable_service.Api", _boom):
                fl, status = await service.get_field_list(**IDS)
        self.assertEqual(status, "ok")
        self.assertIsNone(fl.read_at)

    async def test_refresh_bypasses_a_cached_list(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        renamed = [SimpleNamespace(id="fldB", name="State", type="singleSelect", options=None)]
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA)):
                service = AirtableService(settings)
                await service.get_field_list(**IDS)
            with mock.patch("app.services.airtable_service.Api", _schema_api(renamed)):
                fl, status = await service.refresh_field_list(**IDS)
                cached, _ = await service.get_field_list(**IDS)
        self.assertEqual(status, "ok")
        self.assertEqual(fl.name_of("fldB"), "State")
        self.assertEqual(cached.name_of("fldB"), "State")
        self.assertEqual(cache.store[self._key(cache)]["hints"], {"State": "select"})

    async def test_refused_is_no_permission_and_negative_caches(self) -> None:
        for code in (401, 403, 404):
            with self.subTest(code=code):
                settings, cache, _api, cache_patch = self._patched([])
                with mock.patch(
                    "app.services.airtable_service.Api", _schema_api(error=_http_error(code))
                ), cache_patch:
                    service = AirtableService(settings)
                    fl, status = await service.refresh_field_list(**IDS)
                self.assertIsNone(fl)
                self.assertEqual(status, "no_permission")
                self.assertIn(f"{self._key(cache)}:schema_negative", cache.store)

    async def test_other_failures_are_failed(self) -> None:
        for error in (_http_error(429), _http_error(503), RequestException("network"), KeyError("tbl")):
            with self.subTest(error=repr(error)):
                settings, cache, _api, cache_patch = self._patched([])
                with mock.patch("app.services.airtable_service.Api", _schema_api(error=error)), cache_patch:
                    service = AirtableService(settings)
                    fl, status = await service.refresh_field_list(**IDS)
                self.assertIsNone(fl)
                self.assertEqual(status, "failed")

    async def test_negative_marker_stops_get_without_a_call(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(error=_http_error(403))):
                service = AirtableService(settings)
                await service.get_field_list(**IDS)
            calls: list = []
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                fl, status = await service.get_field_list(**IDS)
                # refresh ignores the marker
                fresh, fresh_status = await service.refresh_field_list(**IDS)
        self.assertEqual((fl, status), (None, "unavailable"))
        self.assertEqual(calls, ["appFAKE00000000AA"])
        self.assertEqual(fresh_status, "ok")
        self.assertIsNotNone(fresh)

    def _marker(self, cache) -> dict:
        return cache.store[f"{self._key(cache)}:schema_negative"]

    async def test_marker_records_status_and_a_token_fingerprint(self) -> None:
        for error, status in (
            (_http_error(403), "no_permission"),
            (_http_error(429), "failed"),
            (KeyError("tbl"), "failed"),
        ):
            with self.subTest(error=repr(error)):
                settings, cache, _api, cache_patch = self._patched([])
                with mock.patch("app.services.airtable_service.Api", _schema_api(error=error)), cache_patch:
                    service = AirtableService(settings)
                    await service.refresh_field_list(**IDS)
                marker = self._marker(cache)
                self.assertEqual(marker["status"], status)
                self.assertEqual(marker["token"], AirtableService._token_fingerprint("pat"))
                self.assertNotIn("pat", str(marker["token"]))
                self.assertIn("reason", marker)

    def test_token_fingerprint(self) -> None:
        fp = AirtableService._token_fingerprint
        self.assertEqual(fp("patSECRET"), fp("  patSECRET  "))
        self.assertNotEqual(fp("patSECRET"), fp("patOTHER"))
        self.assertNotIn("SECRET", fp("patSECRET"))
        self.assertEqual(len(fp("patSECRET")), 16)
        self.assertIsNone(fp(""))
        self.assertIsNone(fp(None))

    async def test_another_tokens_refusal_does_not_stop_this_token(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(error=_http_error(403))):
                service = AirtableService(settings)
                _, refused = await service.get_field_list(**{**IDS, "api_key": "pat-no-schema"})
            self.assertEqual(refused, "no_permission")
            calls: list = []
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                fl, status = await service.get_field_list(**{**IDS, "api_key": "pat-good"})
        self.assertEqual(status, "ok")
        self.assertEqual(len(calls), 1)
        self.assertEqual(fl.id_of("Status"), "fldB")

    async def test_the_same_tokens_refusal_stops_it_without_a_call(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(error=_http_error(403))):
                service = AirtableService(settings)
                await service.get_field_list(**IDS)
            calls: list = []
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                # Same token, surrounding whitespace aside.
                fl, status = await service.get_field_list(**{**IDS, "api_key": " pat "})
        self.assertEqual((fl, status), (None, "unavailable"))
        self.assertEqual(calls, [])

    async def test_another_tokens_failed_read_still_stops_this_token(self) -> None:
        # A rate limit or an outage is about the table, not the token.
        for error in (_http_error(429), RequestException("network"), KeyError("tbl")):
            with self.subTest(error=repr(error)):
                settings, cache, _api, cache_patch = self._patched([])
                with cache_patch:
                    with mock.patch("app.services.airtable_service.Api", _schema_api(error=error)):
                        service = AirtableService(settings)
                        await service.get_field_list(**{**IDS, "api_key": "pat-a"})
                    calls: list = []
                    with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                        fl, status = await service.get_field_list(**{**IDS, "api_key": "pat-b"})
                self.assertEqual((fl, status), (None, "unavailable"))
                self.assertEqual(calls, [])

    async def test_marker_without_details_is_honoured_as_before(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        cache.store[f"{self._key(cache)}:schema_negative"] = {
            "reason": "fetch_failed", "checked_at": "2026-11-29T00:00:00+00:00",
        }
        calls: list = []
        with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)), cache_patch:
            service = AirtableService(settings)
            fl, status = await service.get_field_list(**IDS)
        self.assertEqual((fl, status), (None, "unavailable"))
        self.assertEqual(calls, [])

    async def test_hints_path_still_honours_any_marker(self) -> None:
        # Unchanged: another token's refusal still means "no hints" there.
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(error=_http_error(403))):
                service = AirtableService(settings)
                await service.refresh_field_list(**{**IDS, "api_key": "pat-no-schema"})
            calls: list = []
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                hints = await service.fetch_table_field_hints(**{**IDS, "api_key": "pat-good"})
        self.assertEqual(hints, {})
        self.assertEqual(calls, [])

    async def test_disabled_cache_get_makes_no_call(self) -> None:
        settings, cache, _api, cache_patch = self._patched([], cache_enabled=False)

        def _boom(*a, **k):
            raise AssertionError("no Airtable call with the cache disabled")

        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", make_fake_api_class([])):
                service = AirtableService(settings)
            with mock.patch("app.services.airtable_service.Api", _boom):
                fl, status = await service.get_field_list(**IDS)
        self.assertEqual((fl, status), (None, "cache_disabled"))


if __name__ == "__main__":
    unittest.main()
