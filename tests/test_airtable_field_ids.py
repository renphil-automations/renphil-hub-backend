"""FI-1 and FI-2 of plan_airtable_field_ids_2026-11-26.md: the field list cache
(§4.2), the ID format check, the resolver, `translate_names`, the `fieldNames`
builder and `relabel_rows` (§4.3, §4.5), for settings saved by field ID (F14).
These are the pure helpers and the service's cache methods.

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
    build_field_names,
    clean_field_names,
    current_field_names,
    field_references,
    holds_field_ids,
    is_field_id,
    referenced_field_ids,
    relabel_rows,
    resolve_settings,
    shows_every_field,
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
#   is_field_id (F9, F14)
# ══════════════════════════════════════════════════════════════════════


def fid(tag: str) -> str:
    """A valid field ID built from an alphanumeric tag (`fldStatus00000000`)."""
    out = ("fld" + tag + "0" * 14)[:17]
    assert is_field_id(out), out
    return out


class IsFieldIdTests(unittest.TestCase):
    def test_the_format(self) -> None:
        self.assertTrue(is_field_id("fldAbCdEfGh1234567"[:17]))
        self.assertTrue(is_field_id("fld" + "0" * 14))
        for bad in (
            "fld" + "A" * 13,  # too short
            "fld" + "A" * 15,  # too long
            "FLD" + "A" * 14,  # case-sensitive prefix
            "fl" + "A" * 15,
            " fld" + "A" * 14,
            "fld" + "A" * 14 + " ",
            "fld" + "A" * 14 + "\n",  # `$` would let this through
            "fld" + "A" * 13 + "_",
            "fld" + "A" * 13 + "}",
            "fld" + "١" * 14,  # non-ASCII digits
            "fld}&{Email" + "A" * 6,
            "Status",
            "",
            None,
            17,
            ["fld" + "A" * 14],
        ):
            with self.subTest(bad=bad):
                self.assertFalse(is_field_id(bad))

    def test_only_an_id_may_go_into_a_formula_unvalidated(self) -> None:
        # The guard FI-3's formula callers rely on: anything that passes is a
        # plain token, so `{...}` can't be closed or escaped from it.
        from app.helpers import airtable_formulas as af

        for value in ("fld" + "A" * 14, fid("Status")):
            self.assertTrue(is_field_id(value))
            self.assertEqual(af.field_ref(value), "{" + value + "}")
        for value in ("fld" + "A" * 13 + "}", "fld}{x" + "A" * 11):
            self.assertFalse(is_field_id(value))


# ══════════════════════════════════════════════════════════════════════
#   fieldNames helpers
# ══════════════════════════════════════════════════════════════════════


class FieldNamesHelperTests(unittest.TestCase):
    def test_clean_drops_malformed_entries(self) -> None:
        raw = {
            fid("A"): ["Status", "Old", "Status", "", 5, "  "],
            fid("B"): [],
            fid("C"): "Status",
            "Status": ["x"],
            "fldShort": ["x"],
            fid("D"): ["Amount"],
        }
        before = copy.deepcopy(raw)
        self.assertEqual(
            clean_field_names(raw), {fid("A"): ["Status", "Old"], fid("D"): ["Amount"]}
        )
        self.assertEqual(raw, before)
        self.assertEqual(clean_field_names(None), {})
        self.assertEqual(clean_field_names(["x"]), {})

    def test_current_names_never_show_the_older_ones(self) -> None:
        raw = {fid("A"): ["State", "Status"], fid("B"): ["Amount"]}
        self.assertEqual(current_field_names(raw), {fid("A"): "State", fid("B"): "Amount"})

    def test_holds_ids_and_shows_every_field(self) -> None:
        self.assertFalse(holds_field_ids({"selectedColumns": ["Status"]}))
        self.assertTrue(holds_field_ids({"sumField": fid("S"), "aggregation": "sum"}))
        self.assertTrue(holds_field_ids({"filters": [{"field": fid("S"), "operator": "eq", "value": 1}]}))
        self.assertEqual(
            referenced_field_ids({"selectedColumns": [fid("A"), "B", fid("A")], "groupField": fid("C")}),
            [fid("C"), fid("A")],
        )
        self.assertTrue(shows_every_field("airtable", {}))
        self.assertTrue(shows_every_field("airtable", {"selectedColumns": ["", None]}))
        self.assertFalse(shows_every_field("airtable", {"selectedColumns": ["Status"]}))
        self.assertFalse(shows_every_field("airtable_metric", {}))
        self.assertFalse(shows_every_field("chart", {}))


# ══════════════════════════════════════════════════════════════════════
#   resolve_settings (§4.3)
# ══════════════════════════════════════════════════════════════════════

NAME, STATUS, AMOUNT, EMAIL, PROGRAM = (
    fid("Name"), fid("Status"), fid("Amount"), fid("Email"), fid("Program"),
)
FULL = [(NAME, "Name"), (STATUS, "Status"), (AMOUNT, "Amount"), (EMAIL, "Email"), (PROGRAM, "Program")]


def _converted_table_settings() -> dict:
    """`_table_settings()` as a converted widget stores it."""
    by_name = {name: field_id for field_id, name in FULL}
    out, translated = translate_names(
        _table_settings(), {field_id: [name] for name, field_id in by_name.items()}
    )
    assert set(translated) == set(by_name), translated
    return out


class ResolveSettingsTests(unittest.TestCase):
    def _list(self, **renamed: str) -> FieldList:
        names = dict(FULL)
        for field_id, new in renamed.items():
            names[field_id] = new
        return _fl(list(names.items()))

    def test_result_unpacks(self) -> None:
        settings, labels, missing = resolve_settings({}, None, None)
        self.assertEqual((settings, labels, missing), ({}, {}, []))

    def test_no_field_list_resolves_nothing(self) -> None:
        settings = _table_settings()
        result = resolve_settings(settings, {NAME: ["Name"]}, None)
        self.assertEqual(result.settings, settings)
        self.assertIsNot(result.settings, settings)
        self.assertEqual(result.labels, {})
        self.assertEqual(result.missing, [])

    def test_no_field_list_labels_ids_from_field_names(self) -> None:
        settings = {"selectedColumns": [STATUS, "Name", AMOUNT]}
        result = resolve_settings(settings, {STATUS: ["State", "Status"]}, None)
        self.assertEqual(result.settings, settings)
        self.assertEqual(result.labels, {STATUS: "State"})
        # A deleted field is decided only from a list.
        self.assertEqual(result.missing, [])

    def test_every_name_becomes_its_id_and_nothing_else_changes(self) -> None:
        settings = _table_settings()
        before = copy.deepcopy(settings)
        result = resolve_settings(settings, None, self._list())
        self.assertEqual(settings, before, "input must not be mutated")
        self.assertEqual(result.settings, _converted_table_settings())
        self.assertEqual(result.settings["title"], "Grants")
        self.assertEqual(result.settings["sourceUrl"], before["sourceUrl"])
        self.assertEqual(result.settings["filters"]["items"][1]["items"][0]["value"], 5)
        self.assertEqual(result.labels, {fid_: name for fid_, name in FULL})
        self.assertEqual(result.missing, [])

    def test_ids_are_kept_and_labelled_with_current_names(self) -> None:
        converted = _converted_table_settings()
        result = resolve_settings(converted, None, self._list(**{STATUS: "State", AMOUNT: "Total"}))
        self.assertEqual(result.settings, converted, "a rename changes nothing saved")
        self.assertEqual(result.labels[STATUS], "State")
        self.assertEqual(result.labels[AMOUNT], "Total")

    def test_names_and_ids_in_one_widget(self) -> None:
        settings = {"selectedColumns": [NAME, "Status"], "defaultSort": {"field": "Amount", "direction": "asc"}}
        result = resolve_settings(settings, None, self._list())
        self.assertEqual(result.settings["selectedColumns"], [NAME, STATUS])
        self.assertEqual(result.settings["defaultSort"], {"field": AMOUNT, "direction": "asc"})

    def test_email_and_program_columns_are_converted_too(self) -> None:
        result = resolve_settings(_table_settings(), None, self._list())
        self.assertEqual(result.settings["personalizeColumn"], EMAIL)
        self.assertEqual(result.settings["programFilterColumn"], PROGRAM)

    def test_name_reuse_an_id_follows_the_original_field(self) -> None:
        # "Status" renamed to "State", and a NEW field took the name "Status".
        new = fid("New")
        fl = _fl([(STATUS, "State"), (new, "Status")])
        result = resolve_settings({"groupField": STATUS}, {STATUS: ["Status"]}, fl)
        self.assertEqual(result.settings["groupField"], STATUS)
        self.assertEqual(result.labels, {STATUS: "State"})

    def test_name_reuse_a_saved_name_follows_its_current_holder(self) -> None:
        # §4.3: a name still saved follows the name's current holder, as
        # today, even when fieldNames knows it as an older name.
        new = fid("New")
        fl = _fl([(STATUS, "State"), (new, "Status")])
        result = resolve_settings({"groupField": "Status"}, {STATUS: ["State", "Status"]}, fl)
        self.assertEqual(result.settings["groupField"], new)

    def test_a_stale_name_is_placed_through_an_older_name(self) -> None:
        # The widget still holds "Status"; the field is now "State" and no
        # field is called "Status".
        fl = self._list(**{STATUS: "State"})
        result = resolve_settings(
            {"sumField": "Status", "aggregation": "sum"}, {STATUS: ["State", "Status"]}, fl
        )
        self.assertEqual(result.settings["sumField"], STATUS)
        self.assertEqual(result.labels, {STATUS: "State"})
        self.assertEqual(result.missing, [])

    def test_an_older_name_two_fields_share_places_nothing(self) -> None:
        other = fid("Other")
        fl = _fl([(STATUS, "State"), (other, "Stage")])
        names = {STATUS: ["State", "Status"], other: ["Stage", "Status"]}
        result = resolve_settings({"groupField": "Status"}, names, fl)
        self.assertEqual(result.settings["groupField"], "Status")
        self.assertEqual([(m.name, m.field_id) for m in result.missing], [("Status", None)])

    def test_an_older_name_of_a_deleted_field_places_nothing(self) -> None:
        fl = _fl([(NAME, "Name")])
        result = resolve_settings({"groupField": "Status"}, {STATUS: ["State", "Status"]}, fl)
        self.assertEqual(result.settings["groupField"], "Status")
        self.assertEqual(len(result.missing), 1)

    def test_deleted_id_is_missing_with_its_role_and_last_known_name(self) -> None:
        names = [(f, n) for f, n in FULL if f != STATUS]
        result = resolve_settings(
            _converted_table_settings(), {STATUS: ["Status", "Stage"]}, _fl(names)
        )
        self.assertEqual(
            [(m.name, m.role, m.field_id) for m in result.missing],
            [
                ("Status", ROLE_FILTER, STATUS),
                ("Status", ROLE_GROUP, STATUS),
                ("Status", ROLE_COLUMN, STATUS),
            ],
        )
        # Kept as saved, and still labelled so it is shown by name.
        self.assertIn(STATUS, result.settings["selectedColumns"])
        self.assertEqual(result.labels[STATUS], "Status")

    def test_deleted_id_without_field_names_is_named_by_its_id(self) -> None:
        result = resolve_settings({"groupField": STATUS}, None, _fl([(NAME, "Name")]))
        self.assertEqual([(m.name, m.field_id) for m in result.missing], [(STATUS, STATUS)])
        self.assertNotIn(STATUS, result.labels)

    def test_unknown_name_is_missing_without_an_id(self) -> None:
        result = resolve_settings({"groupField": "Ghost"}, None, _list(Name=NAME))
        self.assertEqual(len(result.missing), 1)
        self.assertIsNone(result.missing[0].field_id)
        self.assertEqual(result.missing[0].role, ROLE_GROUP_FIELD)
        self.assertEqual(result.settings["groupField"], "Ghost")

    def test_missing_active_flags(self) -> None:
        fl = _list(Name=NAME)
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
            # The same rules for a deleted ID.
            ({"aggregation": "sum", "sumField": STATUS}, True),
            ({"aggregation": "count", "sumField": STATUS}, False),
        ]
        for settings, active in cases:
            with self.subTest(settings=settings):
                result = resolve_settings(settings, None, fl)
                self.assertEqual([m.active for m in result.missing], [active])

    def test_chart_count_field_equal_to_the_group_field_is_inactive(self) -> None:
        # `_chart_count_field` ignores a count field that is the group field.
        settings = {"groupField": "G", "countField": " G ", "countDistinct": True}
        result = resolve_settings(settings, None, _list(Name=NAME))
        self.assertEqual(
            {(m.role, m.active) for m in result.missing},
            {(ROLE_GROUP_FIELD, True), (ROLE_COUNT, False)},
        )
        other = {"groupField": "G", "countField": "C", "countDistinct": True}
        result = resolve_settings(other, None, _list(G=fid("G")))
        self.assertEqual([(m.role, m.active) for m in result.missing], [(ROLE_COUNT, True)])
        # Both saved as the same ID: the same rule.
        same = {"groupField": STATUS, "countField": STATUS, "countDistinct": True}
        result = resolve_settings(same, None, _list(Name=NAME))
        self.assertEqual(
            {(m.role, m.active) for m in result.missing},
            {(ROLE_GROUP_FIELD, True), (ROLE_COUNT, False)},
        )

    def test_detail_fields_need_the_click_through_and_a_title(self) -> None:
        fl = _list(Title=fid("T"))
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
        fl = _list(Name=NAME)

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

        fl = _list(Name=NAME)
        for field in ("Gone", fid("Gone")):
            trees = [
                [{"field": field, "operator": "eq", "value": "x"}],
                [{"field": field, "operator": "between", "value": "x"}],
                [{"field": field, "operator": "eq", "value": ""}],
                {"type": "group", "conjunction": "xor", "items": [
                    {"field": field, "operator": "eq", "value": "x"},
                ]},
                {"field": field, "operator": "eq", "value": "x"},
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
        result = resolve_settings({"filters": filters}, None, _list(Name=NAME))
        active = [m.name for m in result.missing if m.active]
        inactive = [m.name for m in result.missing if not m.active]
        self.assertEqual(len(active), MAX_FILTER_CONDITIONS - 1)
        self.assertEqual(
            inactive,
            [f"F{i}" for i in range(MAX_FILTER_CONDITIONS - 1, MAX_FILTER_CONDITIONS + 2)],
        )

    def test_dropped_filter_rows_are_still_converted(self) -> None:
        settings = {"filters": [{"field": "Status", "operator": "between", "value": 1}]}
        result = resolve_settings(settings, None, _fl([(STATUS, "Status")]))
        self.assertEqual(result.settings["filters"][0]["field"], STATUS)

    def test_padded_name_resolves_through_the_list(self) -> None:
        # Readers strip these names today, so padding is not "deleted".
        org = fid("Org")
        settings = {
            "aggregation": "count", "countDistinct": True, "countField": " Org ",
            "groupField": "Status ",
            "filters": [{"field": " Status", "operator": "eq", "value": "A"}],
        }
        result = resolve_settings(settings, None, _fl([(org, "Org"), (STATUS, "Status")]))
        self.assertEqual(result.missing, [])
        self.assertEqual(result.settings["countField"], org)
        self.assertEqual(result.settings["groupField"], STATUS)
        self.assertEqual(result.settings["filters"][0]["field"], STATUS)

    def test_padded_stale_name_is_placed_through_field_names(self) -> None:
        fl = _fl([(STATUS, "State")])
        result = resolve_settings({"sumField": " Status "}, {STATUS: ["State", "Status"]}, fl)
        self.assertEqual(result.settings["sumField"], STATUS)

    def test_exact_name_wins_over_the_stripped_one(self) -> None:
        padded = fid("Padded")
        fl = _fl([(STATUS, "Status"), (padded, " Status")])
        result = resolve_settings({"selectedColumns": [" Status"]}, None, fl)
        self.assertEqual(result.settings["selectedColumns"], [padded])

    def test_padded_name_of_a_gone_field_is_still_missing(self) -> None:
        result = resolve_settings({"groupField": " Ghost "}, None, _list(Name=NAME))
        self.assertEqual([(m.name, m.field_id) for m in result.missing], [(" Ghost ", None)])
        self.assertEqual(result.settings["groupField"], " Ghost ")

    def test_a_name_and_the_id_of_one_field_in_a_list_collapse(self) -> None:
        fl = _fl([(STATUS, "Status")])
        result = resolve_settings({"drilldownFields": ["Status", STATUS]}, None, fl)
        self.assertEqual(result.settings["drilldownFields"], [STATUS])
        result = resolve_settings({"drilldownFields": [STATUS, "Status"]}, None, fl)
        self.assertEqual(result.settings["drilldownFields"], [STATUS])

    def test_saved_duplicate_stays_as_saved(self) -> None:
        result = resolve_settings({"selectedColumns": ["A", "A"]}, None, _list(A=fid("A")))
        self.assertEqual(result.settings["selectedColumns"], [fid("A"), fid("A")])
        result = resolve_settings({"selectedColumns": [STATUS, STATUS]}, None, _fl([(STATUS, "S")]))
        self.assertEqual(result.settings["selectedColumns"], [STATUS, STATUS])

    def test_bad_field_names_entries_are_ignored(self) -> None:
        names = {STATUS: "Status", "Name": [NAME], fid("X"): [None, ""]}
        result = resolve_settings({"selectedColumns": [STATUS]}, names, None)
        self.assertEqual(result.labels, {})

    def test_legacy_flat_filter_list(self) -> None:
        settings = {"filters": [{"field": "Status", "operator": "eq", "value": "A"}]}
        result = resolve_settings(settings, None, _fl([(STATUS, "Status")]))
        self.assertEqual(result.settings["filters"], [{"field": STATUS, "operator": "eq", "value": "A"}])

    def test_unrelated_settings_untouched(self) -> None:
        settings = {"title": "Status", "note": "Amount", "aggregation": "sum", "sumField": "Amount"}
        result = resolve_settings(settings, None, _fl([(AMOUNT, "Amount")]))
        self.assertEqual(result.settings, {**settings, "sumField": AMOUNT})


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
    # Status was renamed State; Name never changed.
    NAMES = {NAME: ["Name"], STATUS: ["State", "Status"]}

    def test_old_tab_names_become_ids(self) -> None:
        incoming = {
            "selectedColumns": ["Name", "Status"],
            "defaultGroup": {"field": "Status", "direction": "asc"},
            "filters": {"type": "group", "conjunction": "and", "items": [
                {"field": "State", "operator": "eq", "value": "A"},
            ]},
            "title": "Status",
        }
        before = copy.deepcopy(incoming)
        out, translated = translate_names(incoming, self.NAMES)
        self.assertEqual(translated, {"Name": NAME, "Status": STATUS, "State": STATUS})
        self.assertEqual(out["selectedColumns"], [NAME, STATUS])
        self.assertEqual(out["defaultGroup"]["field"], STATUS)
        self.assertEqual(out["filters"]["items"][0]["field"], STATUS)
        self.assertEqual(out["title"], "Status")
        self.assertEqual(incoming, before, "input must not be mutated")

    def test_ids_in_are_unchanged(self) -> None:
        incoming = {"selectedColumns": [NAME, STATUS], "sumField": AMOUNT}
        out, translated = translate_names(incoming, self.NAMES)
        self.assertEqual(out, incoming)
        self.assertEqual(translated, {})

    def test_unknown_name_stays_a_name(self) -> None:
        out, translated = translate_names({"selectedColumns": ["Brand New", "Name"]}, self.NAMES)
        self.assertEqual(out["selectedColumns"], ["Brand New", NAME])
        self.assertEqual(translated, {"Name": NAME})

    def test_current_name_wins_over_another_fields_older_name(self) -> None:
        # fldA was "Status", renamed "State"; fldB is now called "Status".
        a, b = fid("A"), fid("B")
        names = {a: ["State", "Status"], b: ["Status", "Stage"]}
        out, _ = translate_names({"sumField": "Status", "groupField": "Stage"}, names)
        self.assertEqual(out["sumField"], b)
        self.assertEqual(out["groupField"], b)

    def test_an_older_name_two_fields_share_is_left_as_a_name(self) -> None:
        a, b = fid("A"), fid("B")
        names = {a: ["State", "Status"], b: ["Phase", "Status"]}
        out, translated = translate_names({"sumField": "Status"}, names)
        self.assertEqual(out["sumField"], "Status")
        self.assertEqual(translated, {})

    def test_a_current_name_two_fields_claim_is_left_as_a_name(self) -> None:
        a, b = fid("A"), fid("B")
        out, _ = translate_names({"sumField": "Status"}, {a: ["Status"], b: ["Status"]})
        self.assertEqual(out["sumField"], "Status")

    def test_padded_name_is_translated(self) -> None:
        out, translated = translate_names({"sumField": " Status "}, self.NAMES)
        self.assertEqual(out["sumField"], STATUS)
        self.assertEqual(translated, {" Status ": STATUS})

    def test_allowed_ids_limits_and_keeps_the_tie_break(self) -> None:
        out, _ = translate_names({"selectedColumns": ["Name", "Status"]}, self.NAMES, allowed_ids=[STATUS])
        self.assertEqual(out["selectedColumns"], ["Name", STATUS])
        # fldB's current "Status" still blocks fldA's older "Status".
        a, b = fid("A"), fid("B")
        names = {a: ["State", "Status"], b: ["Status"]}
        out, _ = translate_names({"sumField": "Status"}, names, allowed_ids=[a])
        self.assertEqual(out["sumField"], "Status")

    def test_no_field_names_is_a_copy(self) -> None:
        incoming = {"selectedColumns": ["A"]}
        out, translated = translate_names(incoming, None)
        self.assertEqual(out, incoming)
        self.assertIsNot(out, incoming)
        self.assertEqual(translated, {})

    def test_the_email_and_program_fields_are_translated_like_the_rest(self) -> None:
        # The canvas save restores them from storage anyway (protected); the
        # conversion uses the same walk.
        out, _ = translate_names(
            {"personalizeColumn": "Status", "programFilterColumn": "Name"}, self.NAMES
        )
        self.assertEqual((out["personalizeColumn"], out["programFilterColumn"]), (STATUS, NAME))


# ══════════════════════════════════════════════════════════════════════
#   build_field_names (F1, §4.5 step 3)
# ══════════════════════════════════════════════════════════════════════


class BuildFieldNamesTests(unittest.TestCase):
    def test_current_name_first_and_older_names_behind(self) -> None:
        settings = {"selectedColumns": [STATUS, NAME]}
        fl = _fl([(NAME, "Name"), (STATUS, "State")])
        out = build_field_names(settings, {STATUS: ["Status", "Phase"], NAME: ["Name"]}, fl)
        self.assertEqual(out, {STATUS: ["State", "Status", "Phase"], NAME: ["Name"]})

    def test_a_name_back_to_an_older_one_moves_to_the_front(self) -> None:
        fl = _fl([(STATUS, "Status")])
        out = build_field_names({"groupField": STATUS}, {STATUS: ["State", "Status"]}, fl)
        self.assertEqual(out, {STATUS: ["Status", "State"]})

    def test_unused_ids_are_dropped(self) -> None:
        fl = _fl([(NAME, "Name"), (STATUS, "Status")])
        out = build_field_names({"groupField": NAME}, {STATUS: ["Status"], NAME: ["Name"]}, fl)
        self.assertEqual(out, {NAME: ["Name"]})

    def test_a_deleted_field_keeps_its_last_known_names(self) -> None:
        fl = _fl([(NAME, "Name")])
        out = build_field_names(
            {"selectedColumns": [NAME, STATUS]}, {STATUS: ["State", "Status"]}, fl
        )
        self.assertEqual(out, {NAME: ["Name"], STATUS: ["State", "Status"]})
        # Never seen and gone: nothing to keep.
        out = build_field_names({"selectedColumns": [AMOUNT]}, None, fl)
        self.assertEqual(out, {})

    def test_a_widget_holding_names_gets_entries_through_the_resolver(self) -> None:
        fl = _fl(FULL)
        resolved = resolve_settings(_table_settings(), None, fl).settings
        out = build_field_names(resolved, None, fl)
        self.assertEqual(out, {f: [n] for f, n in FULL})

    def test_every_field_table_keeps_every_current_name(self) -> None:
        extra = fid("Extra")
        fl = _fl([(NAME, "Name"), (STATUS, "State"), (extra, "Extra")])
        out = build_field_names(
            {"filters": [{"field": STATUS, "operator": "eq", "value": "A"}]},
            {STATUS: ["Status"], extra: ["Old Extra"]},
            fl,
            every_field=True,
        )
        # Older names only for the referenced field.
        self.assertEqual(out, {STATUS: ["State", "Status"], NAME: ["Name"], extra: ["Extra"]})

    def test_building_twice_changes_nothing(self) -> None:
        fl = _fl([(NAME, "Name"), (STATUS, "State")])
        settings = {"selectedColumns": [STATUS, NAME]}
        once = build_field_names(settings, {STATUS: ["Status"]}, fl)
        self.assertEqual(build_field_names(settings, once, fl), once)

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
            "widget_field_list", {"base_id": IDS["base_id"], "table_id": IDS["table_id"]}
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

    async def test_two_refused_tokens_each_read_live_once(self) -> None:
        # FI-2 (§4.2): before, the shared marker held one token at a time, so
        # A and B kept overwriting each other's refusal and every request
        # read live.
        settings, cache, _api, cache_patch = self._patched([])
        calls: list = []
        with cache_patch, mock.patch(
            "app.services.airtable_service.Api", _schema_api(error=_http_error(403), calls=calls)
        ):
            service = AirtableService(settings)
            statuses = []
            for _round in range(3):
                for token in ("pat-a", "pat-b"):
                    _, status = await service.get_field_list(**{**IDS, "api_key": token})
                    statuses.append(status)
        self.assertEqual(len(calls), 2, "one live read per token, not one per request")
        self.assertEqual(statuses, ["no_permission"] * 2 + ["unavailable"] * 4)
        for token in ("pat-a", "pat-b"):
            fingerprint = AirtableService._token_fingerprint(token)
            key = f"{self._key(cache)}:schema_negative:{fingerprint}"
            self.assertEqual(cache.store[key]["status"], "no_permission")
            self.assertNotIn(token, key)

    async def test_refusals_never_stop_a_token_that_can_read(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(error=_http_error(403))):
                service = AirtableService(settings)
                await service.get_field_list(**{**IDS, "api_key": "pat-a"})
                await service.get_field_list(**{**IDS, "api_key": "pat-b"})
            calls: list = []
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                fl, status = await service.get_field_list(**{**IDS, "api_key": "pat-good"})
                # The refused tokens are still refused without a call...
                _, a_status = await service.get_field_list(**{**IDS, "api_key": "pat-a"})
        self.assertEqual(status, "ok")
        self.assertEqual(len(calls), 1)
        # ...but the good token's read filled the shared list, which serves
        # anyone (the token rule is the callers', §4.2: `fieldNames`).
        self.assertEqual(a_status, "ok")

    async def test_a_refusal_still_writes_the_shared_marker_for_the_hints_path(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch, mock.patch(
            "app.services.airtable_service.Api", _schema_api(error=_http_error(403))
        ):
            service = AirtableService(settings)
            await service.refresh_field_list(**IDS)
        self.assertEqual(self._marker(cache)["status"], "no_permission")

    async def test_read_field_list_for_sync(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        calls: list = []
        with cache_patch, mock.patch(
            "app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)
        ):
            service = AirtableService(settings)
            first, s1 = await service.read_field_list_for_sync(**IDS, fresh=False)
            cached, s2 = await service.read_field_list_for_sync(**IDS, fresh=False)
            fresh, s3 = await service.read_field_list_for_sync(**IDS, fresh=True)
        self.assertEqual((s1, s2, s3), ("ok", "ok", "ok"))
        self.assertEqual(len(calls), 2, "cache-first, then one forced live read")

    async def test_sync_read_without_a_record_reads_live_once_per_failure(self) -> None:
        # A widget whose token can't read the schema never gets a
        # `fieldNames` record, so every config PUT asks for a fresh read.
        # Without the marker check that was one live call per widget per Save.
        for code, first in ((403, "no_permission"), (500, "failed")):
            with self.subTest(code=code):
                settings, cache, _api, cache_patch = self._patched([])
                calls: list = []
                with cache_patch, mock.patch(
                    "app.services.airtable_service.Api",
                    _schema_api(error=_http_error(code), calls=calls),
                ):
                    service = AirtableService(settings)
                    statuses = [
                        (await service.read_field_list_for_sync(**IDS, fresh=True))[1]
                        for _ in range(4)
                    ]
                    self.assertEqual(statuses, [first] + ["unavailable"] * 3)
                    self.assertEqual(len(calls), 1)
                    # A token this request saved is read live all the same.
                    _, status = await service.read_field_list_for_sync(
                        **IDS, fresh=True, token_changed=True
                    )
                    self.assertEqual(status, first)
                    self.assertEqual(len(calls), 2)

    async def test_sync_read_without_a_record_ignores_another_tokens_refusal(self) -> None:
        settings, cache, _api, cache_patch = self._patched([])
        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", _schema_api(error=_http_error(403))):
                service = AirtableService(settings)
                await service.read_field_list_for_sync(
                    **{**IDS, "api_key": "pat-no-schema"}, fresh=True
                )
            calls: list = []
            with mock.patch("app.services.airtable_service.Api", _schema_api(SCHEMA, calls=calls)):
                fl, status = await service.read_field_list_for_sync(
                    **{**IDS, "api_key": "pat-good"}, fresh=True
                )
                # Never the shared cache for a token that has no record yet.
                await service.read_field_list_for_sync(
                    **{**IDS, "api_key": "pat-other"}, fresh=True
                )
        self.assertEqual(status, "ok")
        self.assertEqual(len(calls), 2)

    async def test_read_field_list_for_sync_makes_no_call_with_the_cache_disabled(self) -> None:
        settings, cache, _api, cache_patch = self._patched([], cache_enabled=False)

        def _boom(*a, **k):
            raise AssertionError("no Airtable call with the cache disabled")

        with cache_patch:
            with mock.patch("app.services.airtable_service.Api", make_fake_api_class([])):
                service = AirtableService(settings)
            with mock.patch("app.services.airtable_service.Api", _boom):
                results = [await service.read_field_list_for_sync(**IDS, fresh=f) for f in (True, False)]
        self.assertEqual(results, [(None, "cache_disabled")] * 2)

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
