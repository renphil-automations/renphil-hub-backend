"""
Program filter, step PF-4 (plan_airtable_program_filter_2026-11-25.md §5.3,
§4.1 "Schema permission (D10)", §7 "Preview" and "Schema permission").

* `FieldTypeTests`: which Airtable fields the filter can use (D7; formula,
  rollup and lookup by their result type, owner 2026-11-26), on real
  pyairtable 3.4 schema models.
* `UnmatchedHelperTests`: `program_unmatched_entries`, including a
  randomized check that it agrees with `program_match` entry by entry.
* `PreviewServiceTests`: `preview_widget_config` returns
  `program_filter_fields` (null without the schema permission, [] with no
  usable field) and the unmatched entries of the chosen field, read from
  the FIRST Airtable read (program field added to its projection, never to
  `rows` / `fields`), with no extra Airtable read; the field-missing case.
* `PreviewHttpTests`: the router reads EVERY program and cluster scope name
  in its `to_thread` step only when the body has the filter on with a
  field (both request shapes), the edit gate unchanged.
* `SchemaPermissionPutTests`: D10 on the config PUT.

Airtable is never called: `pyairtable.Api` is replaced by fakes.
"""

from __future__ import annotations

import random
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, RequestException

from tests.test_airtable_widget_cache import (  # noqa: E402  (sets env defaults first)
    FAKE_URL,
    FakeCacheService,
    _AirtableCacheFixture,
)
from tests.test_airtable_program_filter_paths import (  # noqa: E402
    ALL,
    AI,
    RECORDS,
    RENAMED,
    _ServiceBase,
    _pf,
    _probed,
    _rec,
    make_formula_api,
    make_missing_field_api,
)

from pyairtable.models.schema import parse_field_schema  # noqa: E402

from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.role import RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.helpers.airtable_program_filter import (  # noqa: E402
    UNMATCHED_SAMPLE_LIMIT,
    _LEADING_BULLET,
    _SEPARATORS,
    _cell_parts,
    normalize_program,
    program_filter_field_usable,
    program_match,
    program_unmatched_entries,
)
from app.services import airtable_row_filter as arf  # noqa: E402
from app.services.airtable_service import AirtableService  # noqa: E402
from app.services.gridstack_service import _raw_component_data  # noqa: E402

# plan_airtable_pat_encryption_2026-12-08.md (P2): this module runs with an
# encryption key; `SchemaPermissionPutNoKeyTests` re-runs SchemaPermissionPutTests with no key and the flag on
# (today's behaviour, tokens in clear).
from tests import _pat_keys as pat_keys  # noqa: E402

setUpModule, tearDownModule = pat_keys.module_key_fixtures()

from datetime import datetime, timezone  # noqa: E402

NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)


# ══════════════════════════════════════════════════════════════════════
#   Schema fixtures (real pyairtable models)
# ══════════════════════════════════════════════════════════════════════


def _field(name: str, kind: str, options: dict | None = None, *, fid: int = 0) -> Any:
    obj: dict[str, Any] = {"id": f"fld{name[:4]}{fid:010d}", "name": name, "type": kind}
    if options is not None:
        obj["options"] = options
    return parse_field_schema(obj)


def _computed(name: str, kind: str, result: dict | None) -> Any:
    options: dict[str, Any] = {"isValid": True}
    if kind == "formula":
        options.update(formula="1", referencedFieldIds=[])
    elif kind == "rollup":
        options.update(fieldIdInLinkedTable="fldX", recordLinkFieldId="fldY", referencedFieldIds=[])
    else:
        options.update(fieldIdInLinkedTable="fldX", recordLinkFieldId="fldY")
    if result is not None:
        options["result"] = result
    return _field(name, kind, options)


TEXT_RESULT = {"type": "singleLineText"}
SELECT_RESULT = {"type": "singleSelect", "options": {"choices": []}}
NUMBER_RESULT = {"type": "number", "options": {"precision": 0}}


def _schema() -> list[Any]:
    """Table order. `True` after a name = usable by the filter."""
    return [
        _field("Name", "singleLineText"),
        _field("Owner", "email"),
        _field("Program", "singleSelect", {"choices": []}),
        _field("Amount", "number", {"precision": 0}),
        _field("Notes", "multilineText"),
        _field("Rich", "richText"),
        _field("Tags", "multipleSelects", {"choices": []}),
        _field("Site", "url"),
        _computed("LkText", "multipleLookupValues", TEXT_RESULT),
        _computed("LkSelect", "multipleLookupValues", SELECT_RESULT),
        _computed("LkNum", "multipleLookupValues", NUMBER_RESULT),
        _computed("LkNone", "multipleLookupValues", None),
        _computed("FmText", "formula", TEXT_RESULT),
        _computed("FmNum", "formula", NUMBER_RESULT),
        _computed("FmNone", "formula", None),
        _computed("RuText", "rollup", TEXT_RESULT),
        _computed("RuNum", "rollup", NUMBER_RESULT),
        _computed("RuNone", "rollup", None),
        SimpleNamespace(name="Link", type="multipleRecordLinks", options=None),
        SimpleNamespace(name="AiText", type="aiText", options=None),
    ]


USABLE = [
    "Name", "Program", "Notes", "Rich", "Tags", "LkText", "LkSelect",
    "FmText", "FmNone", "RuText", "RuNone",
]


def with_schema(api_cls, schema: list[Any] | None):
    """`api_cls` whose `.base(id).schema().table(id)` serves `schema`
    (`None`: refused, like a token without schema.bases:read)."""

    class _SchemaApi(api_cls):  # type: ignore[misc, valid-type]
        def base(self, base_id):
            if schema is None:
                raise RequestException("PAT lacks schema.bases:read scope")
            table = SimpleNamespace(fields=list(schema))
            return SimpleNamespace(schema=lambda: SimpleNamespace(table=lambda _tid: table))

    return _SchemaApi


# ══════════════════════════════════════════════════════════════════════
#   D7 field types
# ══════════════════════════════════════════════════════════════════════


class FieldTypeTests(unittest.TestCase):
    def test_each_type_in_or_out(self) -> None:
        for field in _schema():
            with self.subTest(field=field.name, type=str(field.type)):
                self.assertEqual(program_filter_field_usable(field), field.name in USABLE)

    def test_lookup_needs_a_known_text_result(self) -> None:
        self.assertTrue(program_filter_field_usable(_computed("L", "multipleLookupValues", TEXT_RESULT)))
        self.assertTrue(program_filter_field_usable(
            _computed("L", "multipleLookupValues", {"type": "multipleSelects", "options": {"choices": []}})
        ))
        self.assertFalse(program_filter_field_usable(_computed("L", "multipleLookupValues", NUMBER_RESULT)))
        self.assertFalse(program_filter_field_usable(_computed("L", "multipleLookupValues", None)))

    def test_formula_and_rollup_by_result_type(self) -> None:
        for kind in ("formula", "rollup"):
            with self.subTest(kind=kind):
                self.assertTrue(program_filter_field_usable(_computed("F", kind, TEXT_RESULT)))
                self.assertTrue(program_filter_field_usable(
                    _computed("F", kind, {"type": "multilineText"})
                ))
                self.assertFalse(program_filter_field_usable(_computed("F", kind, NUMBER_RESULT)))
                # No result type in the schema: can't be told, offered.
                self.assertTrue(program_filter_field_usable(_computed("F", kind, None)))

    def test_plain_dict_options_and_unknown_shapes(self) -> None:
        self.assertTrue(program_filter_field_usable(SimpleNamespace(
            name="L", type="multipleLookupValues", options={"result": {"type": "singleSelect"}}
        )))
        self.assertFalse(program_filter_field_usable(SimpleNamespace(name="X")))
        self.assertFalse(program_filter_field_usable(SimpleNamespace(name="X", type="checkbox")))


# ══════════════════════════════════════════════════════════════════════
#   Unmatched entries (pure)
# ══════════════════════════════════════════════════════════════════════

NAMES = frozenset({"AI", "Bio", "AI Lab", "Arts, Culture", "Educación"})


def _unmatched(values, names=NAMES, **kw):
    return program_unmatched_entries(values, names, **kw)


def _key(text: str) -> str:
    """The dedupe key of one entry: normalized, bullet-less when bulleted."""
    entry = normalize_program(text)
    bulletless = normalize_program(_LEADING_BULLET.sub("", entry)) if entry else ""
    return bulletless if bulletless and bulletless != entry else entry


class UnmatchedHelperTests(unittest.TestCase):
    def test_known_names_are_not_reported(self) -> None:
        self.assertEqual(_unmatched(["AI", "bio", "  ai   lab ", ["AI", "Bio"]]), ([], 0))

    def test_text_with_every_separator(self) -> None:
        cell = "AI; Ghost | Other\nBio,Phantom\r\nAI Spirit"
        self.assertEqual(_unmatched([cell]), (["Ghost", "Other", "Phantom", "Spirit"], 4))

    def test_list_elements_whole_and_non_strings_ignored(self) -> None:
        self.assertEqual(
            _unmatched([["AI", "Mystery", None, "", "  ", 3, {"x": 1}, "AI, Data"]]),
            (["Mystery", "AI, Data"], 2),
        )

    def test_bullets_in_long_text(self) -> None:
        self.assertEqual(_unmatched(["- AI\n- Ghost\n* Bio\n• AI Lab\n1. Bio"]), (["Ghost"], 1))
        # A single bulleted entry that names a program is covered.
        self.assertEqual(_unmatched(["• Bio"]), ([], 0))

    def test_bulleted_and_plain_spellings_are_one_name(self) -> None:
        self.assertEqual(_unmatched(["- Ghost", "Ghost", "• ghost\n2. GHOST"]), (["Ghost"], 1))
        self.assertEqual(_unmatched(["Ghost", "- Ghost"]), (["Ghost"], 1))
        # A lone bullet stays as it is (nothing left once stripped).
        self.assertEqual(_unmatched(["-"]), (["-"], 1))

    def test_long_entries_are_cut(self) -> None:
        long_entry = "Word " * 40  # 200 characters
        shown, count = _unmatched([long_entry, long_entry.upper()])
        self.assertEqual(count, 1)
        self.assertEqual(shown, [long_entry.strip()[:100].rstrip() + "..."])
        self.assertLessEqual(len(shown[0]), 103)
        exact = "x" * 100
        self.assertEqual(_unmatched([exact]), ([exact], 1))

    def test_first_pass_does_not_strip_bullets(self) -> None:
        # Performance guard for program_match's hot first pass.
        self.assertEqual(
            [b for _raw, _entry, b in _cell_parts("- AI; * Bio", bullets=False)], ["", ""]
        )
        self.assertEqual(
            [b for _raw, _entry, b in _cell_parts("- AI; * Bio", bullets=True)], ["ai", "bio"]
        )

    def test_nbsp_and_invisible_characters(self) -> None:
        self.assertEqual(_unmatched(["AI Lab", "AI​", " Ghost "]), (["Ghost"], 1))

    def test_accents(self) -> None:
        decomposed = "Educación"
        self.assertEqual(_unmatched([decomposed, "EDUCACIÓN"]), ([], 0))
        self.assertEqual(_unmatched(["Educacion"]), (["Educacion"], 1))

    def test_name_containing_a_comma(self) -> None:
        self.assertEqual(_unmatched(["Arts, Culture"]), ([], 0))
        self.assertEqual(_unmatched(["Arts;Culture | Music"]), (["Music"], 1))
        self.assertEqual(_unmatched(["- Arts\n- Culture"]), ([], 0))
        # Alone, or out of order, the parts are no program.
        self.assertEqual(_unmatched(["Arts"]), (["Arts"], 1))
        self.assertEqual(_unmatched(["Culture, Arts"]), (["Culture", "Arts"], 2))
        # A list element is never split, so it must equal the name.
        self.assertEqual(_unmatched([["Arts", "Culture"]]), (["Arts", "Culture"], 2))
        self.assertEqual(_unmatched([["Arts, Culture"]]), ([], 0))

    def test_empty_cells_are_never_reported(self) -> None:
        self.assertEqual(
            _unmatched([None, "", "   ", ", ; |\n", [], [None, ""], 0, 12.5, True, {"error": "#ERROR"}]),
            ([], 0),
        )

    def test_cap_count_dedupe_and_order(self) -> None:
        values = [f"Ghost {i}" for i in range(25)] + ["ghost 3", "GHOST  4", "Ghost 0"]
        shown, count = _unmatched(values)
        self.assertEqual(count, 25)
        self.assertEqual(len(shown), UNMATCHED_SAMPLE_LIMIT)
        self.assertEqual(shown, [f"Ghost {i}" for i in range(20)])
        # Dedupe keeps the first spelling seen.
        self.assertEqual(_unmatched(["  gHost ", "Ghost"]), (["gHost"], 1))

    def test_no_names_at_all_reports_everything(self) -> None:
        self.assertEqual(_unmatched(["AI; Bio"], names=frozenset()), (["AI", "Bio"], 2))

    def test_agrees_with_program_match(self) -> None:
        """Randomized: an entry is reported exactly when `program_match`
        with all names rejects it alone; and a cell with something in it but
        nothing reported is a cell `program_match` accepts."""
        rng = random.Random(4242)
        pool = [
            "AI", "ai", "AI Lab", "AI  Lab", "AI Lab", "Bio", "BIO", "Arts", "Culture",
            "Educación", "Educación", "Educacion", "Ghost", "AI​", "Lab",
            "- AI", "* Bio", "• Ghost", "1. AI", "2.0 Fund", "", " ",
        ]
        seps = [",", ";", "|", "\n", ", ", " ; ", "\r\n", " "]
        for _ in range(3000):
            parts = [rng.choice(pool) for _ in range(rng.randint(1, 5))]
            cell = parts[0]
            for part in parts[1:]:
                cell += rng.choice(seps) + part
            shown, count = program_unmatched_entries([cell], NAMES, limit=100)
            self.assertEqual(len(shown), count)
            for entry in shown:
                self.assertFalse(program_match(entry, NAMES), (cell, entry))
            # Every raw part rejected alone and not part of a multi-entry
            # name run must be reported (only "Arts"/"Culture" can form one).
            # Keys as the helper keys them: bullet-less for bulleted entries.
            reported = {_key(e) for e in shown}
            for raw in _SEPARATORS.split(cell):
                key = _key(raw)
                if not key:
                    continue
                if program_match(raw, NAMES):
                    self.assertNotIn(key, reported, (cell, raw))
                elif key not in ("arts", "culture"):
                    self.assertIn(key, reported, (cell, raw))
            has_entries = any(normalize_program(p) for p in _SEPARATORS.split(cell))
            if has_entries and count == 0:
                self.assertTrue(program_match(cell, NAMES), cell)

    def test_single_entry_reported_iff_program_match_rejects(self) -> None:
        rng = random.Random(7)
        alphabet = ["A", "I", "a", "i", " ", " ", "-", "*", "•", "1", ".", "B", "o", "L", "b"]
        for _ in range(4000):
            entry = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 7)))
            if _SEPARATORS.search(entry) or not normalize_program(entry):
                continue
            shown, _count = program_unmatched_entries([entry], NAMES)
            self.assertEqual(bool(shown), not program_match(entry, NAMES), repr(entry))


# ══════════════════════════════════════════════════════════════════════
#   preview_widget_config
# ══════════════════════════════════════════════════════════════════════

SCOPE_NAMES = frozenset(normalize_program(n) for n in ("AI", "Bio"))


def _record_reads(log: list) -> list[dict]:
    return [entry for entry in log if entry.get("max_records") != 1]


class PreviewServiceTests(_ServiceBase):
    def _service(self, *, records=None, schema: list | None = None, missing: bool = False):
        log: list = []
        base = (
            make_missing_field_api(RENAMED if records is None else records, log)
            if missing
            else make_formula_api(RECORDS if records is None else records, log)
        )
        cache = FakeCacheService()
        api = mock.patch("app.services.airtable_service.Api", with_schema(base, schema))
        patch_cache = mock.patch("app.services.airtable_service.get_cache_service", return_value=cache)
        api.start()
        patch_cache.start()
        self.addCleanup(api.stop)
        self.addCleanup(patch_cache.stop)
        return AirtableService(_settings_obj()), log

    async def _preview(self, service, *, selected=None, program=None, names=SCOPE_NAMES, **kw):
        return await service.preview_widget_config(
            url=FAKE_URL, api_key="pat", caller_email="a@example.com",
            selected_columns=selected, personalize_enabled=kw.pop("personalize", False),
            personalize_column=kw.pop("personalize_column", None),
            program_filter=program, program_scope_names=names, **kw,
        )

    # -- program_filter_fields ------------------------------------------------

    async def test_fields_in_table_order_from_the_same_schema_read(self) -> None:
        service, log = self._service(schema=_schema())
        for program in (None, _pf(AI)):
            with self.subTest(program=program):
                resp = await self._preview(service, program=program)
                self.assertTrue(resp.field_types_available)
                self.assertEqual(resp.program_filter_fields, USABLE)

    async def test_null_without_the_schema_permission(self) -> None:
        service, log = self._service(schema=None)
        resp = await self._preview(service, program=_pf(AI))
        self.assertFalse(resp.field_types_available)
        self.assertIsNone(resp.program_filter_fields)
        self.assertIsNone(resp.model_dump()["program_filter_fields"])

    async def test_empty_list_when_no_field_is_usable(self) -> None:
        schema = [_field("Owner", "email"), _field("Amount", "number", {"precision": 0})]
        service, log = self._service(schema=schema)
        resp = await self._preview(service)
        self.assertEqual(resp.program_filter_fields, [])

    async def test_defaults_for_old_clients(self) -> None:
        from app.models.airtable import AirtableEditorPreviewResponse

        resp = AirtableEditorPreviewResponse(base_id="b", table_id="t")
        self.assertIsNone(resp.program_filter_fields)
        self.assertEqual(resp.program_filter_unmatched, [])
        self.assertEqual(resp.program_filter_unmatched_count, 0)

    # -- unmatched --------------------------------------------------------------

    async def test_unmatched_from_the_rows_before_either_filter(self) -> None:
        # RECORDS' Program cells: "AI", ["AI","Bio"], "Bio; Climate", None,
        # "Climate", "AI Lab". Climate and "AI Lab" are no Hub scope here.
        service, log = self._service(schema=_schema())
        for access in (AI, ALL):
            with self.subTest(access=access):
                resp = await self._preview(
                    service, program=_pf(access), personalize=True, personalize_column="Owner"
                )
                self.assertEqual(resp.program_filter_unmatched, ["Climate", "AI Lab"])
                self.assertEqual(resp.program_filter_unmatched_count, 2)
                self.assertEqual(resp.unpersonalized_row_count, 6)

    async def test_program_field_fetched_on_the_first_read_but_not_returned(self) -> None:
        for access, expected_reads in ((ALL, 1), (AI, 2)):
            with self.subTest(access=access):
                service, log = self._service(schema=_schema())
                resp = await self._preview(service, selected=["Name"], program=_pf(access))
                reads = _record_reads(log)
                self.assertEqual(reads[0]["fields"], ["Name", "Program"])
                # No third read and no field probe: the first read naming
                # the field proves it exists.
                self.assertEqual(len(log), expected_reads, log)
                self.assertFalse(_probed(log))
                self.assertEqual(resp.fields, ["Name"])
                for row in resp.rows:
                    self.assertNotIn("Program", row)
                self.assertEqual(resp.program_filter_unmatched, ["Climate", "AI Lab"])

    async def test_selected_program_field_stays_in_rows(self) -> None:
        service, log = self._service(schema=_schema())
        resp = await self._preview(service, selected=["Name", "Program"], program=_pf(ALL))
        self.assertEqual(_record_reads(log)[0]["fields"], ["Name", "Program"])
        self.assertTrue(all("Program" in row for row in resp.rows if row["id"] != "r3"))
        self.assertEqual(resp.fields, ["Name", "Program"])

    async def test_filter_off_or_no_names_adds_nothing(self) -> None:
        cases = {
            "filter off": dict(program=None),
            "names not passed": dict(program=_pf(ALL), names=None),
            "blank field": dict(program=_pf(ALL, column="  ")),
        }
        for label, kw in cases.items():
            with self.subTest(label):
                service, log = self._service(schema=_schema())
                resp = await self._preview(service, selected=["Name"], **kw)
                self.assertEqual(_record_reads(log)[0]["fields"], ["Name"])
                self.assertEqual(resp.program_filter_unmatched, [])
                self.assertEqual(resp.program_filter_unmatched_count, 0)

    async def test_unmatched_on_varied_cells(self) -> None:
        records = [
            _rec("x0", Name="a", Program="- AI\n- Ghost"),
            _rec("x1", Name="b", Program="AI ;  Phantom "),
            _rec("x2", Name="c", Program=["Bio", "Spirit", None]),
            _rec("x3", Name="d", Program=""),
            _rec("x4", Name="e", Program=7),
            _rec("x5", Name="f", Program="ghost"),
        ]
        service, log = self._service(records=records, schema=_schema())
        resp = await self._preview(service, program=_pf(ALL))
        # "- Ghost" (rich text bullet) and "ghost" are one name.
        self.assertEqual(resp.program_filter_unmatched, ["Ghost", "Phantom", "Spirit"])
        self.assertEqual(resp.program_filter_unmatched_count, 3)

    async def test_twenty_cap_and_count(self) -> None:
        records = [_rec(f"g{i}", Name=str(i), Program=f"Ghost {i}") for i in range(30)]
        service, log = self._service(records=records, schema=_schema())
        resp = await self._preview(service, program=_pf(ALL))
        self.assertEqual(len(resp.program_filter_unmatched), 20)
        self.assertEqual(resp.program_filter_unmatched_count, 30)

    # -- field missing (PF-3 post-review) --------------------------------------

    async def test_field_missing_blocks_with_fields_and_no_unmatched(self) -> None:
        for selected in (None, ["Name"]):
            with self.subTest(selected=selected):
                service, log = self._service(schema=_schema(), missing=True)
                for attempt in range(2):
                    resp = await self._preview(service, selected=selected, program=_pf(AI))
                    self.assertTrue(resp.personalize_blocked)
                    self.assertEqual(resp.blocked_reason, arf.PROGRAM_FIELD_MISSING)
                    self.assertEqual(resp.rows, [])
                    self.assertEqual(resp.program_filter_unmatched, [])
                    self.assertEqual(resp.program_filter_unmatched_count, 0)
                    self.assertEqual(resp.program_filter_fields, USABLE)
                    self.assertEqual(resp.unpersonalized_row_count, 6)
                    if selected:
                        self.assertEqual(resp.fields, ["Name"])
                    else:
                        self.assertIn("Program Area", resp.fields)
                # Remembered: the second preview did not name the missing
                # field again. With a selection, only the first preview's
                # first read was rejected (the probe is not counted here).
                rejected = [e for e in _record_reads(log) if e.get("rejected") is True]
                self.assertEqual(len(rejected), 1 if selected else 0, log)


def _settings_obj():
    from tests.test_airtable_program_filter_paths import _settings

    return _settings()


# ══════════════════════════════════════════════════════════════════════
#   Router: scope names read, preview shapes
# ══════════════════════════════════════════════════════════════════════


class _ScopedFixture(_AirtableCacheFixture):
    ALICE = "alice@example.com"  # program AI
    ADMIN = "pf4-admin@example.com"
    VIEWER = "viewer@example.com"

    def setUp(self) -> None:
        super().setUp()
        member = RoleV2(key="pf4_member", name="Member", is_public=False, is_system=False,
                        created_at=NOW)
        scopes = [
            ScopeV2(key="pf4_ai", name="AI", type="program", is_universal=False,
                    is_public=False, is_system=False, created_at=NOW),
            ScopeV2(key="pf4_bio", name="Bio", type="program", is_universal=False,
                    is_public=False, is_system=False, created_at=NOW),
            # A cluster nobody holds: still a known name (all scopes, not the caller's).
            ScopeV2(key="pf4_climate", name="Climate", type="cluster", is_universal=False,
                    is_public=False, is_system=False, created_at=NOW),
            # A plain scope (NULL type): not a program, so "AI Lab" stays unmatched.
            ScopeV2(key="pf4_ailab", name="AI Lab", type=None, is_universal=False,
                    is_public=False, is_system=False, created_at=NOW),
        ]
        self.db.add_all([member, *scopes])
        self.db.commit()
        user = self._seed_hub_user(self.ALICE)
        self.db.add(RoleAssignmentV2(user_id=user.id, role_id=member.id, scope_id=scopes[0].id,
                                     created_at=NOW))
        self.db.commit()


class PreviewHttpTests(_ScopedFixture):
    def _post(self, email: str, body: dict, *, schema: list | None = None):
        log: list = []
        with mock.patch(
            "app.services.airtable_service.Api", with_schema(make_formula_api(RECORDS, log), schema)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service", return_value=FakeCacheService()
        ):
            resp = self.client.post("/data/airtable/component/preview", json=body,
                                    headers=self._auth(email))
        return resp, log

    def _spy(self):
        from app.routers import airtable as router_mod

        real = router_mod.all_program_scope_names
        calls: list = []

        def spy(db):
            calls.append(db)
            return real(db)

        return mock.patch.object(router_mod, "all_program_scope_names", side_effect=spy), calls

    def test_link_shape_checks_against_every_program_and_cluster(self) -> None:
        component = self._seed_widget("pf4-link", extra_data={"selectedColumns": ["Name"]})
        self._grant(email=self.ALICE, node=("component", component.id), level="edit")
        patch, calls = self._spy()
        with patch:
            resp, log = self._post(self.ALICE, {
                "link": "pf4-link", "selectedColumns": ["Name"],
                "programFilterEnabled": True, "programFilterColumn": "Program",
            }, schema=_schema())
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(len(calls), 1)
        # "Climate" is a cluster nobody holds: known. "AI Lab" is a NULL-type scope: unknown.
        self.assertEqual(body["program_filter_unmatched"], ["AI Lab"])
        self.assertEqual(body["program_filter_unmatched_count"], 1)
        self.assertEqual(body["program_filter_fields"], USABLE)
        self.assertEqual(body["fields"], ["Name"])
        self.assertEqual({r["Name"] for r in body["rows"]}, {"Alpha", "Bravo"})
        for row in body["rows"]:
            self.assertNotIn("Program", row)
        # No scope list in the response: only cell text.
        self.assertNotIn("Bio", repr(body["program_filter_unmatched"]))

    def test_own_token_shape_reads_the_names_too(self) -> None:
        patch, calls = self._spy()
        with patch:
            resp, log = self._post(self.ALICE, {
                "pat": "own-pat", "sourceUrl": FAKE_URL,
                "programFilterEnabled": True, "programFilterColumn": "Program",
            })
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(resp.json()["program_filter_unmatched"], ["AI Lab"])
        self.assertIsNone(resp.json()["program_filter_fields"])

    def test_no_db_read_and_no_extra_field_when_not_needed(self) -> None:
        component = self._seed_widget("pf4-off")
        self._grant(email=self.ALICE, node=("component", component.id), level="edit")
        bodies = [
            {"link": "pf4-off", "selectedColumns": ["Name"]},
            {"link": "pf4-off", "selectedColumns": ["Name"], "programFilterEnabled": False,
             "programFilterColumn": "Program"},
            {"link": "pf4-off", "selectedColumns": ["Name"], "programFilterEnabled": True,
             "programFilterColumn": " "},
            {"pat": "own", "sourceUrl": FAKE_URL, "selectedColumns": ["Name"]},
        ]
        for body in bodies:
            with self.subTest(body=body):
                patch, calls = self._spy()
                with patch:
                    resp, log = self._post(self.ALICE, body)
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(calls, [])
                self.assertEqual(log[0]["fields"], ["Name"])
                self.assertEqual(resp.json()["program_filter_unmatched"], [])

    def test_edit_gate_unchanged(self) -> None:
        component = self._seed_widget("pf4-gate")
        self._grant(email=self.VIEWER, node=("component", component.id), level="view")
        patch, calls = self._spy()
        with patch:
            resp, log = self._post(self.VIEWER, {
                "link": "pf4-gate", "programFilterEnabled": True, "programFilterColumn": "Program",
            })
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(calls, [], "no scope read for a caller without edit")
        self.assertEqual(log, [], "no Airtable read for a caller without edit")


# ══════════════════════════════════════════════════════════════════════
#   D10: the config PUT checks the token's schema permission
# ══════════════════════════════════════════════════════════════════════


def make_schema_check_api(outcome: str, calls: list):
    """A fake `Api` for the D10 check. `outcome`: "ok", "403", "401",
    "404", "500", "network". Records (token, base) for every `.base()`."""

    class _CheckApi:
        def __init__(self, api_key: str, *, retry_strategy: object = None) -> None:
            self.api_key = api_key

        def base(self, base_id: str):
            calls.append((self.api_key, base_id))
            if outcome == "network":
                raise RequestsConnectionError("connection reset")
            if outcome != "ok":
                code = int(outcome)
                raise HTTPError(f"{code} Client Error", response=SimpleNamespace(status_code=code))
            table = SimpleNamespace(fields=[])
            return SimpleNamespace(schema=lambda: SimpleNamespace(table=lambda _tid: table))

        def table(self, base_id: str, table_id: str):
            raise AssertionError("the D10 check reads the schema only")

    return _CheckApi


class SchemaPermissionPutTests(_ScopedFixture):
    LINK = "pf4-put"

    def setUp(self) -> None:
        super().setUp()
        warm = mock.patch("app.routers.airtable._warm_after_config_save")
        warm.start()
        self.addCleanup(warm.stop)
        # The field-ID sync after a config save (plan_airtable_field_ids
        # FI-2) reads the field list itself; these tests count D10's own
        # schema calls, so that read is stubbed out (no list: nothing
        # written). It is tested in test_airtable_field_id_sync.py.
        field_ids_read = mock.patch(
            "app.services.airtable_service.AirtableService.read_field_list_for_sync",
            new=mock.AsyncMock(return_value=(None, "cache_disabled")),
        )
        field_ids_read.start()
        self.addCleanup(field_ids_read.stop)
        self.component = self._seed_widget(self.LINK)
        self.admin_auth = self._auth(self.ADMIN, roles=["Hub Admin"])
        lock = self.client.put(f"/v2/tabs/{self.root['documentId']}/lock", json={},
                               headers=self.admin_auth)
        self.edit_token = lock.json()["data"]["lock_token"]

    def _stored(self) -> dict:
        self.db.expire_all()
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        return dict(_raw_component_data(self.db, component))

    def _put(self, body: dict, outcome: str = "ok", *, headers: dict | None = None,
             cache: FakeCacheService | None = None):
        calls: list = []
        with mock.patch(
            "app.services.airtable_service.Api", make_schema_check_api(outcome, calls)
        ), mock.patch(
            "app.services.airtable_service.get_cache_service",
            return_value=cache or FakeCacheService(),
        ):
            resp = self.client.put(
                f"/data/airtable/component/{self.LINK}/config", json=body,
                headers=headers or {**self.admin_auth, "X-Edit-Tokens": self.edit_token},
            )
        return resp, calls

    def _assert_rejected(self, resp, before: dict, message_start: str) -> None:
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertTrue(resp.json()["detail"].startswith(message_start), resp.text)
        self.assertEqual(self._stored(), before)

    ON = {"programFilterEnabled": True, "programFilterColumn": "Program"}

    def test_turning_on_without_the_permission_is_400_and_nothing_written(self) -> None:
        for outcome in ("403", "401", "404"):
            with self.subTest(outcome=outcome):
                before = self._stored()
                resp, calls = self._put({**self.ON, "sourceUrl": FAKE_URL}, outcome)
                self._assert_rejected(resp, before, "This component's Airtable token needs")
                self.assertEqual(calls, [("fake-pat", "appFAKE00000000AA")])

    def test_turning_on_with_the_permission_is_ok(self) -> None:
        resp, calls = self._put(self.ON)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["programFilterEnabled"])
        self.assertEqual(calls, [("fake-pat", "appFAKE00000000AA")])

    def test_new_token_while_on(self) -> None:
        self.assertEqual(self._put(self.ON)[0].status_code, 200)
        before = self._stored()
        resp, calls = self._put({"pat": "new-pat-without"}, "403")
        self._assert_rejected(resp, before, "This component's Airtable token needs")
        self.assertEqual(calls, [("new-pat-without", "appFAKE00000000AA")], "checks the NEW token")
        resp, calls = self._put({"pat": "new-pat-with"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(calls, [("new-pat-with", "appFAKE00000000AA")])
        pat_keys.assert_stored_token(self, self._stored()["pat"], "new-pat-with")

    def test_turning_on_without_any_token_is_400_with_its_own_message(self) -> None:
        before = self._stored()
        resp, calls = self._put({**self.ON, "pat": None})
        self._assert_rejected(resp, before, "Add an Airtable token for this component")
        self.assertEqual(calls, [])
        # No token stored at all.
        self.assertEqual(self._put({"pat": None})[0].status_code, 200)
        before = self._stored()
        resp, calls = self._put(self.ON)
        self._assert_rejected(resp, before, "Add an Airtable token for this component")
        self.assertEqual(calls, [])

    def test_resending_the_stored_values_is_never_checked(self) -> None:
        """The canvas save resends every protected setting on each save
        (`planAirtableConfigFlush`). A permission removed later, or a
        network failure, must not reject those saves."""
        self.assertEqual(self._put(self.ON)[0].status_code, 200)
        for outcome in ("403", "network"):
            for body in (
                self.ON,
                {"pat": "fake-pat"},
                {**self.ON, "pat": " fake-pat ", "sourceUrl": FAKE_URL,
                 "personalizeEnabled": True, "personalizeColumn": "Owner"},
            ):
                with self.subTest(outcome=outcome, body=body):
                    resp, calls = self._put(body, outcome)
                    self.assertEqual(resp.status_code, 200, resp.text)
                    self.assertEqual(calls, [])
        self.assertTrue(self._stored()["personalizeEnabled"])

    def test_off_then_on_again_is_checked(self) -> None:
        self.assertEqual(self._put(self.ON)[0].status_code, 200)
        self.assertEqual(self._put({"programFilterEnabled": False}, "403")[0].status_code, 200)
        before = self._stored()
        resp, calls = self._put(self.ON, "403")
        self._assert_rejected(resp, before, "This component's Airtable token needs")
        self.assertEqual(len(calls), 1)

    def test_new_token_with_a_new_url_is_checked_against_the_new_url(self) -> None:
        self.assertEqual(self._put(self.ON)[0].status_code, 200)
        other = "https://airtable.com/appOTHER0000000AA/tblOTHER0000000BB"
        resp, calls = self._put({"pat": "pat-2", "sourceUrl": other})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(calls, [("pat-2", "appOTHER0000000AA")])

    def test_the_check_never_writes_the_shared_schema_cache(self) -> None:
        cache = FakeCacheService()
        resp, calls = self._put(self.ON, cache=cache)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(calls), 1)
        self.assertFalse([k for k in cache.store if "widget_field_list" in k], cache.store)

    def test_stale_edit_session_makes_no_airtable_call(self) -> None:
        before = self._stored()
        resp, calls = self._put(self.ON, headers=self.admin_auth)  # no X-Edit-Tokens
        self.assertNotEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("schema.bases:read", resp.text)
        self.assertEqual(calls, [])
        self.assertEqual(self._stored(), before)

    def test_network_failure_is_400_with_the_retry_message(self) -> None:
        for outcome in ("network", "500"):
            with self.subTest(outcome=outcome):
                before = self._stored()
                resp, calls = self._put(self.ON, outcome)
                self._assert_rejected(resp, before, "Couldn't check this component's Airtable token")

    def test_off_and_unrelated_updates_make_no_airtable_call(self) -> None:
        self.assertEqual(self._put(self.ON)[0].status_code, 200)
        for body in (
            {"programFilterEnabled": False},
            {"programFilterColumn": "Program Area"},
            {"personalizeEnabled": False},
            {"pat": ""},
            {"sourceUrl": FAKE_URL},
        ):
            with self.subTest(body=body):
                resp, calls = self._put(body, "403")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(calls, [])
        # Filter off: a new token is no longer D10's business, but F5b
        # (plan_airtable_field_ids §4.7, FI-4) checks every new token, with
        # its own message. Tested in test_airtable_deleted_fields.py.
        resp, calls = self._put({"pat": "another"}, "403")
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertTrue(resp.json()["detail"].startswith("This Airtable token needs"), resp.text)
        self.assertEqual(calls, [("another", "appFAKE00000000AA")])

    def test_blank_field_is_d9_without_an_airtable_call(self) -> None:
        before = self._stored()
        resp, calls = self._put({"programFilterEnabled": True}, "403")
        self._assert_rejected(resp, before, "Select a field for the program filter")
        self.assertEqual(calls, [])

    def test_never_trusts_the_shared_schema_cache(self) -> None:
        cache = FakeCacheService()
        key = cache.build_key("widget_field_list", {"base_id": "appFAKE00000000AA",
                                                "table_id": "tblFAKE00000000BB"})
        cache.store[key] = {"Name": "text"}  # a positive cached by another token
        before = self._stored()
        resp, calls = self._put(self.ON, "403", cache=cache)
        self._assert_rejected(resp, before, "This component's Airtable token needs")
        self.assertEqual(len(calls), 1)

    def test_caller_without_edit_makes_no_airtable_call(self) -> None:
        self._grant(email=self.VIEWER, node=("component", self.component.id), level="view")
        before = self._stored()
        resp, calls = self._put(self.ON, headers=self._auth(self.VIEWER))
        self.assertIn(resp.status_code, (403, 404), resp.text)
        self.assertEqual(calls, [])
        self.assertEqual(self._stored(), before)


if __name__ == "__main__":
    unittest.main()


class SchemaPermissionPutNoKeyTests(pat_keys.NoKeyMixin, SchemaPermissionPutTests):
    """SchemaPermissionPutTests with no key and the flag on: tokens in clear."""
