"""
Program filter, step PF-2 (plan_airtable_program_filter_2026-11-25.md §4.1-§4.3, §7).

* `ProgramMatchTests`, `NormalizeProgramTests`, `ResolveProgramGateTests`:
  the pure helper `app/helpers/airtable_program_filter.py`.
* `ProgramAccessTests`: `program_access_for_user` against an in-memory SQLite
  v2 schema, with typed scopes and edges created directly.
* `ProgramFilterConfigTests`: the two new settings through the config `PUT`
  (D9 required-field rule, edit gate) and the two writes that must never
  change them (the canvas save and the single-component save).

Nothing filters rows yet in PF-2, so there is no row-path test here. Airtable
is never called: the config route's warm-on-save task is mocked out.

Same self-contained fixture convention as `test_airtable_personalize.py` and
`test_airtable_widget_cache.py` (in-memory SQLite, JWT minted locally, real
admin rows via `tests/_real_admin.seed_real_admin`, `_grant` for view/edit).
"""

from __future__ import annotations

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

from app.helpers.airtable_program_filter import (
    ProgramAccess,
    normalize_program,
    program_match,
    resolve_program_gate,
)

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+psycopg2://validation:validation@localhost/validation",
)
os.environ.setdefault(
    "DATABASE_URL_V2",
    "postgresql+psycopg2://validation:validation@localhost/validation_v2",
)
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-airtable-program-filter-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2, get_db_v2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.gridstack import GridstackV2  # noqa: E402
from app.db_v2.models.hub import HubV2  # noqa: E402
from app.db_v2.models.resource_grant import NODE_COLUMNS, ResourceGrantV2  # noqa: E402
from app.db_v2.models.role import RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2  # noqa: E402
from app.db_v2.models.tab import TabV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.gridstack_service import (  # noqa: E402
    AIRTABLE_PROTECTED_DATA_FIELDS,
    AIRTABLE_WIDGET_TYPE,
    PROGRAM_FILTER_FIELD_REQUIRED_MESSAGE,
    _raw_component_data,
    _write_component_data,
    create_tab_v2,
    get_airtable_component_config,
    update_tab_content_v2,
)
from app.services.nav_tab_service import create_nav_tab_v2, get_nav_tab_by_document_id  # noqa: E402
from app.services.program_access_service import program_access_for_user  # noqa: E402
from app.services.rbac_graph_service import RbacClosures  # noqa: E402
from tests._real_admin import seed_real_admin  # noqa: E402

# plan_airtable_pat_encryption_2026-12-08.md (P2): this module runs with an
# encryption key; `ProgramFilterConfigNoKeyTests` re-runs ProgramFilterConfigTests with no key and the flag on
# (today's behaviour, tokens in clear).
from tests import _pat_keys as pat_keys  # noqa: E402

setUpModule, tearDownModule = pat_keys.module_key_fixtures()

FAKE_URL = "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwFAKE00000000CC"
NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)


def _names(*names: str) -> frozenset[str]:
    return frozenset(normalize_program(n) for n in names)


# ══════════════════════════════════════════════════════════════════════
#   Pure helper
# ══════════════════════════════════════════════════════════════════════


class NormalizeProgramTests(unittest.TestCase):
    def test_case_and_spaces(self) -> None:
        self.assertEqual(normalize_program("  AI   Lab "), "ai lab")

    def test_nbsp_and_other_whitespace_collapse(self) -> None:
        self.assertEqual(normalize_program("AI Lab"), "ai lab")
        self.assertEqual(normalize_program("AI\t  Lab"), "ai lab")

    def test_composed_and_decomposed_accents_are_equal(self) -> None:
        composed = "Educación"
        decomposed = "Educación"
        self.assertNotEqual(composed, decomposed)
        self.assertEqual(normalize_program(composed), normalize_program(decomposed))

    def test_casefold_not_just_lower(self) -> None:
        self.assertEqual(normalize_program("STRASSE"), normalize_program("Straße"))

    def test_invisible_format_characters_are_removed(self) -> None:
        for raw in ("AI​", "﻿AI", "A­I", "A⁠I"):
            with self.subTest(raw=repr(raw)):
                self.assertEqual(normalize_program(raw), "ai")

    def test_zero_width_joiners_are_kept(self) -> None:
        self.assertEqual(normalize_program("A‍I"), "a‍i")

    def test_idempotent(self) -> None:
        for raw in ("  AI Lab ", "Educación", "STRASSE​"):
            once = normalize_program(raw)
            self.assertEqual(normalize_program(once), once)

    def test_non_string_is_empty(self) -> None:
        for value in (None, 3, 2.5, True, ["AI"], {"a": 1}):
            with self.subTest(value=value):
                self.assertEqual(normalize_program(value), "")


class ProgramMatchTests(unittest.TestCase):
    NAMES = _names("AI", "Climate Futures", "Arts, Culture", "Educación")

    def assertMatch(self, value, names=None) -> None:  # noqa: N802
        self.assertTrue(program_match(value, names if names is not None else self.NAMES), repr(value))

    def assertNoMatch(self, value, names=None) -> None:  # noqa: N802
        self.assertFalse(program_match(value, names if names is not None else self.NAMES), repr(value))

    # -- each D7 field type ---------------------------------------------------

    def test_single_select_string(self) -> None:
        self.assertMatch("AI")
        self.assertNoMatch("Health")

    def test_single_line_text(self) -> None:
        self.assertMatch("Climate Futures, Health")

    def test_long_text_with_new_lines(self) -> None:
        self.assertMatch("Health\nClimate Futures\n")
        self.assertMatch("Health\r\nAI")

    def test_multi_select_list(self) -> None:
        self.assertMatch(["Health", "AI"])
        self.assertNoMatch(["Health", "Bio"])

    def test_lookup_list(self) -> None:
        self.assertMatch(["Climate Futures"])

    def test_rollup_or_formula_string(self) -> None:
        # A rollup ARRAYJOIN or formula output arrives as a plain string.
        self.assertMatch("Health; AI")

    def test_formula_error_object_never_matches(self) -> None:
        self.assertNoMatch({"specialValue": "NaN"})
        self.assertNoMatch({"error": "#ERROR!"})

    # -- separators -----------------------------------------------------------

    def test_each_separator(self) -> None:
        for sep in (",", ";", "|", "\n"):
            with self.subTest(sep=repr(sep)):
                self.assertMatch(f"Health{sep}AI")
                self.assertMatch(f"AI{sep}Health")

    def test_unicode_line_breaks_separate_and_never_join(self) -> None:
        for sep in (" ", " ", "\x85", "\v", "\f"):
            with self.subTest(sep=repr(sep)):
                self.assertMatch(f"Health{sep}AI")
                # Joining the two lines into "health ai" would be wrong.
                self.assertNoMatch(f"Health{sep}AI", names=_names("Health AI"))

    def test_invisible_characters_in_the_cell(self) -> None:
        self.assertMatch("AI​, Health")
        self.assertMatch(["﻿AI"])

    def test_raw_names_match_the_same_on_strings_and_lists(self) -> None:
        raw = frozenset({"  Climate FUTURES ", "Arts, Culture"})
        self.assertTrue(program_match("climate futures", raw))
        self.assertTrue(program_match(["climate futures"], raw))
        self.assertTrue(program_match(["arts,  culture"], raw))

    def test_delimiter_character_in_a_cell_is_just_whitespace(self) -> None:
        self.assertNoMatch("AI\x1fLab", names=_names("AI"))
        self.assertMatch("Climate\x1fFutures")

    def test_mixed_separators_and_extra_spaces(self) -> None:
        self.assertMatch("Health ,  Bio ;Ops|  \n   Climate   Futures  ")
        self.assertMatch(" ;; , AI ,, ")

    # -- whole names, case ----------------------------------------------------

    def test_case_insensitive(self) -> None:
        self.assertMatch("ai")
        self.assertMatch("CLIMATE FUTURES")
        self.assertMatch(["climate futures"])

    def test_ai_never_matches_ai_lab(self) -> None:
        self.assertNoMatch("AI Lab")
        self.assertNoMatch("AI Lab, Health")
        self.assertNoMatch(["AI Lab"])
        self.assertNoMatch("Open AI")
        self.assertNoMatch("AIs")

    def test_longer_name_not_matched_by_a_part(self) -> None:
        self.assertNoMatch("Climate")
        self.assertNoMatch("Futures")

    def test_name_containing_a_comma(self) -> None:
        self.assertMatch("Arts, Culture")
        self.assertMatch("Health; Arts, Culture")
        self.assertMatch("Arts,Culture")
        self.assertMatch(["Arts, Culture"])
        # Half of the name alone is not the name.
        self.assertNoMatch("Arts")
        self.assertNoMatch("Culture; Health")

    # -- normalization --------------------------------------------------------

    def test_nbsp_in_the_cell(self) -> None:
        self.assertMatch("Climate Futures")
        self.assertMatch(["Climate  Futures"])

    def test_accents_composed_vs_decomposed(self) -> None:
        self.assertMatch("Educación")
        self.assertMatch(["EDUCACIÓN"])

    def test_accents_are_not_stripped(self) -> None:
        self.assertNoMatch("Educacion")

    # -- empty and odd values -------------------------------------------------

    def test_empty_null_and_numbers(self) -> None:
        for value in (None, "", "   ", ",;|", [], 0, 42, 3.14, True, False):
            with self.subTest(value=value):
                self.assertNoMatch(value)

    def test_list_with_nulls_and_non_strings(self) -> None:
        self.assertMatch([None, "", 3, "AI"])
        self.assertNoMatch([None, "", 3, {"name": "AI"}])

    def test_list_element_with_a_comma_is_not_split(self) -> None:
        self.assertNoMatch(["AI, Data"])
        self.assertNoMatch(["Health; AI"])
        self.assertMatch(["AI, Data", "AI"])

    def test_empty_name_set_never_matches(self) -> None:
        self.assertNoMatch("AI", names=frozenset())
        self.assertNoMatch(["AI"], names=frozenset())

    def test_blank_names_in_the_set_are_ignored(self) -> None:
        self.assertNoMatch("", names=frozenset({""}))
        self.assertNoMatch(", ;", names=frozenset({"", " "}))

    def test_plain_set_is_accepted(self) -> None:
        self.assertTrue(program_match("AI", {"ai"}))

    # -- long text bullets ----------------------------------------------------

    def test_bulleted_long_text(self) -> None:
        self.assertMatch("- Health\n- AI\n")
        self.assertMatch("* Climate Futures")
        self.assertMatch("• AI")
        self.assertMatch("•AI")
        self.assertMatch("1. Health\n2. AI")

    def test_bullet_fallback_keeps_whole_name_rule(self) -> None:
        self.assertNoMatch("- AI Lab\n- Health")

    def test_bullets_are_not_stripped_from_list_elements(self) -> None:
        self.assertNoMatch(["- AI"])

    def test_numbered_bullet_needs_a_space(self) -> None:
        # "2.0 Fund" must not become "0 fund".
        self.assertNoMatch("2.0 Fund", names=_names("0 Fund"))
        self.assertMatch("2. 0 Fund", names=_names("0 Fund"))

    def test_unbulleted_match_still_wins(self) -> None:
        # A program whose own name starts with a dash still matches as is.
        self.assertMatch("- Special", names=_names("- Special"))


class ResolveProgramGateTests(unittest.TestCase):
    def test_off_is_never_blocked(self) -> None:
        self.assertFalse(resolve_program_gate(enabled=False, column=None))
        self.assertFalse(resolve_program_gate(enabled=False, column=""))
        self.assertFalse(resolve_program_gate(enabled=False, column="Program"))

    def test_on_with_a_field_is_not_blocked(self) -> None:
        self.assertFalse(resolve_program_gate(enabled=True, column="Program"))

    def test_on_with_no_field_is_blocked(self) -> None:
        for column in (None, "", "   "):
            with self.subTest(column=column):
                self.assertTrue(resolve_program_gate(enabled=True, column=column))


class ProgramAccessDataclassTests(unittest.TestCase):
    def test_default_is_restricted_with_no_names(self) -> None:
        access = ProgramAccess()
        self.assertFalse(access.unrestricted)
        self.assertEqual(access.names, frozenset())


# ══════════════════════════════════════════════════════════════════════
#   Program access (DB)
# ══════════════════════════════════════════════════════════════════════


class _DbFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        BaseV2.metadata.create_all(self.engine)
        self._session_factory = sessionmaker(bind=self.engine)
        self.db = self._session_factory()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    # -- builders -------------------------------------------------------------

    def _role(self, key: str, *, is_public: bool = False) -> int:
        row = RoleV2(key=key, name=key.title(), is_public=is_public, is_system=False, created_at=NOW)
        self.db.add(row)
        self.db.commit()
        return row.id

    def _scope(
        self,
        name: str,
        *,
        type_: str | None = None,
        is_universal: bool = False,
        is_public: bool = False,
    ) -> int:
        row = ScopeV2(
            key=name.lower().replace(" ", "_"),
            name=name,
            type=type_,
            is_universal=is_universal,
            is_public=is_public,
            is_system=False,
            created_at=NOW,
        )
        self.db.add(row)
        self.db.commit()
        return row.id

    def _edge(self, parent_id: int, child_id: int) -> None:
        self.db.add(ScopeEdgeV2(parent_scope_id=parent_id, child_scope_id=child_id, created_at=NOW))
        self.db.commit()

    def _user(self, email: str) -> int:
        row = UserV2(work_email=email, has_signed_in=True, created_at=NOW)
        self.db.add(row)
        self.db.commit()
        return row.id

    def _assign(self, user_id: int, role_id: int, scope_id: int) -> int:
        row = RoleAssignmentV2(user_id=user_id, role_id=role_id, scope_id=scope_id, created_at=NOW)
        self.db.add(row)
        self.db.commit()
        return row.id


class ProgramAccessTests(_DbFixture):
    """`program_access_for_user` (§4.3, §7 "Access")."""

    def setUp(self) -> None:
        super().setUp()
        # The lattice ends, as on Dev: "All Scopes" (universal) and "Hub"
        # (public, NULL type), "User" (public role) and "Hub Admin".
        self.all_scopes = self._scope("All Scopes", is_universal=True)
        self.hub = self._scope("Hub", is_public=True)
        self.user_role = self._role("user", is_public=True)
        self.member = self._role("member")
        self.hub_admin = self._role("hub_admin")

        # Cluster "Climate" -> programs "Carbon" and "Water"; program "AI";
        # a plain (NULL type) parent scope "Portfolio" -> programs "AI" and
        # "Bio"; and a plain NULL-type scope "Ops".
        self.climate = self._scope("Climate", type_="cluster")
        self.carbon = self._scope("Carbon", type_="program")
        self.water = self._scope("Water", type_="program")
        self._edge(self.climate, self.carbon)
        self._edge(self.climate, self.water)

        self.ai = self._scope("AI", type_="program")
        self.bio = self._scope("Bio", type_="program")
        self.portfolio = self._scope("Portfolio")
        self._edge(self.portfolio, self.ai)
        self._edge(self.portfolio, self.bio)

        self.ops = self._scope("Ops")

        self.alice = self._user("alice@example.com")

    def _access(self, user_id: int | None = None, **kw) -> ProgramAccess:
        return program_access_for_user(self.db, self.alice if user_id is None else user_id, **kw)

    def test_direct_program(self) -> None:
        self._assign(self.alice, self.member, self.ai)
        access = self._access()
        self.assertFalse(access.unrestricted)
        self.assertEqual(access.names, _names("AI"))

    def test_cluster_gives_its_programs(self) -> None:
        self._assign(self.alice, self.member, self.climate)
        self.assertEqual(self._access().names, _names("Climate", "Carbon", "Water"))

    def test_plain_parent_scope_gives_its_programs(self) -> None:
        self._assign(self.alice, self.member, self.portfolio)
        # "Portfolio" itself has a NULL type, so only its programs count.
        self.assertEqual(self._access().names, _names("AI", "Bio"))

    def test_program_does_not_give_its_cluster(self) -> None:
        self._assign(self.alice, self.member, self.carbon)
        names = self._access().names
        self.assertEqual(names, _names("Carbon"))
        self.assertNotIn(normalize_program("Climate"), names)
        self.assertNotIn(normalize_program("Water"), names)

    def test_union_of_several_assignments_any_role(self) -> None:
        self._assign(self.alice, self.member, self.ai)
        self._assign(self.alice, self.user_role, self.water)
        self.assertEqual(self._access().names, _names("AI", "Water"))

    def test_all_scopes_with_a_non_admin_role_is_unrestricted(self) -> None:
        self._assign(self.alice, self.member, self.all_scopes)
        access = self._access()
        self.assertTrue(access.unrestricted)

    def test_real_admin_row_is_unrestricted(self) -> None:
        user_id = seed_real_admin(self._session_factory, "admin@example.com")
        self.assertTrue(self._access(user_id).unrestricted)

    def test_hub_admin_role_on_a_non_universal_scope_is_not_unrestricted(self) -> None:
        # A6: holding All Scopes counts, not the Hub Admin role.
        self._assign(self.alice, self.hub_admin, self.ai)
        access = self._access()
        self.assertFalse(access.unrestricted)
        self.assertEqual(access.names, _names("AI"))

    def test_only_the_default_user_hub_pair_gives_none(self) -> None:
        self._assign(self.alice, self.user_role, self.hub)
        access = self._access()
        self.assertFalse(access.unrestricted)
        self.assertEqual(access.names, frozenset())

    def test_public_scope_never_counts_even_with_programs(self) -> None:
        self._assign(self.alice, self.member, self.ai)
        self.assertNotIn(normalize_program("Hub"), self._access().names)

    def test_no_assignments_gives_none(self) -> None:
        self.assertEqual(self._access(), ProgramAccess())

    def test_unknown_or_missing_user_gives_none(self) -> None:
        self.assertEqual(self._access(999_999), ProgramAccess())
        self.assertEqual(program_access_for_user(self.db, None), ProgramAccess())

    def test_plain_scope_with_no_children_gives_none(self) -> None:
        self._assign(self.alice, self.member, self.ops)
        self.assertEqual(self._access().names, frozenset())

    def test_renamed_scope_applies_at_once(self) -> None:
        self._assign(self.alice, self.member, self.ai)
        self.assertEqual(self._access().names, _names("AI"))
        row = self.db.get(ScopeV2, self.ai)
        row.name = "AI and  Society"
        self.db.commit()
        self.assertEqual(self._access().names, _names("AI and Society"))

    def test_removed_assignment_applies_at_once(self) -> None:
        assignment_id = self._assign(self.alice, self.member, self.ai)
        self._assign(self.alice, self.member, self.water)
        self.assertEqual(self._access().names, _names("AI", "Water"))
        self.db.delete(self.db.get(RoleAssignmentV2, assignment_id))
        self.db.commit()
        self.assertEqual(self._access().names, _names("Water"))

    def test_shares_a_passed_closures_snapshot(self) -> None:
        self._assign(self.alice, self.member, self.climate)
        closures = RbacClosures(self.db)
        with mock.patch(
            "app.services.program_access_service.RbacClosures",
            side_effect=AssertionError("built a second snapshot"),
        ):
            access = self._access(closures=closures)
        self.assertEqual(access.names, _names("Climate", "Carbon", "Water"))

    def test_works_with_the_routers_lazy_closures(self) -> None:
        from app.routers.airtable import _LazyRbacClosures

        self._assign(self.alice, self.member, self.all_scopes)
        self.assertTrue(self._access(closures=_LazyRbacClosures(self.db)).unrestricted)


# ══════════════════════════════════════════════════════════════════════
#   Settings: config PUT (D9), edit gate, protection
# ══════════════════════════════════════════════════════════════════════


class ProgramFilterConfigTests(unittest.TestCase):
    EDITOR = "editor@example.com"
    VIEWER = "viewer@example.com"
    LINK = "pf2-table-widget"

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"ALLOWED_EMAIL_DOMAIN": "renphil.org,example.com"})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        BaseV2.metadata.create_all(self.engine)
        self._session_factory = sessionmaker(bind=self.engine)
        self.db = self._session_factory()

        self.db.add(HubV2(document_id="hub-doc"))
        self.db.commit()

        app = create_app()

        def _override_db():
            db = self._session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db_v2] = _override_db
        self.client = TestClient(app, raise_server_exceptions=False)

        nav = create_nav_tab_v2(self.db, title="Nav PF2")
        nav_row = get_nav_tab_by_document_id(self.db, nav["documentId"])
        self.root = create_tab_v2(self.db, title="Root PF2", nav_tab_id=nav_row.id)
        self.root_tab = self.db.query(TabV2).filter(TabV2.document_id == self.root["documentId"]).first()
        self.root_tab_id = self.root_tab.id
        gridstack = (
            self.db.query(GridstackV2)
            .filter(GridstackV2.parent_tab_id == self.root_tab_id, GridstackV2.parent_id.is_(None))
            .first()
        )

        component = ComponentV2(
            link=self.LINK, title="PF2", type=AIRTABLE_WIDGET_TYPE, gridstack_id=gridstack.id
        )
        self.db.add(component)
        self.db.commit()
        self.db.refresh(component)
        self.component_id = component.id
        _write_component_data(
            self.db,
            component,
            {
                "sourceUrl": FAKE_URL,
                "pat": "fake-pat",
                "selectedColumns": [],
                "filters": [],
                "personalizeEnabled": False,
                "personalizeColumn": None,
            },
        )
        self.db.commit()

        self._grant(self.EDITOR, "edit")
        self._grant(self.VIEWER, "view")

        # The warm-on-save background task opens its own DB session and calls
        # Airtable; out of scope here.
        warm = mock.patch("app.routers.airtable._warm_after_config_save")
        warm.start()
        self.addCleanup(warm.stop)
        # D10 (PF-4): turning the filter on checks the token's schema
        # permission live. These tests are about D9 and the gates, so the
        # token passes; never a real Airtable call. D10 itself is tested in
        # test_airtable_program_filter_preview.py.
        schema_ok = mock.patch(
            "app.services.airtable_service.AirtableService.check_schema_permission",
            return_value=True,
        )
        schema_ok.start()
        self.addCleanup(schema_ok.stop)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    # -- helpers --------------------------------------------------------------

    def _grant(self, email: str, level: str) -> None:
        user = UserV2(work_email=email, has_signed_in=True, created_at=NOW)
        self.db.add(user)
        self.db.commit()
        self.db.add(
            ResourceGrantV2(
                **{NODE_COLUMNS["component"]: self.component_id},
                user_id=user.id,
                level=level,
                created_at=NOW,
            )
        )
        self.db.commit()

    def _auth(self, email: str) -> dict:
        token = jwt.encode(
            {
                "sub": email,
                "name": email.split("@")[0],
                "roles": [],
                "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
            },
            os.environ["JWT_SECRET_KEY"],
            algorithm=os.environ["JWT_ALGORITHM"],
        )
        return {"Authorization": f"Bearer {token}"}

    def _session_headers(self, email: str) -> dict:
        from app.services.edit_lock_service import acquire

        token = acquire(self.db, ("tab", self.root_tab_id), email).token
        return {**self._auth(email), "X-Edit-Tokens": token}

    def _put(self, body: dict, email: str | None = None):
        email = email or self.EDITOR
        return self.client.put(
            f"/data/airtable/component/{self.LINK}/config",
            json=body,
            headers=self._session_headers(email),
        )

    def _stored(self) -> dict:
        self.db.expire_all()
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        return dict(_raw_component_data(self.db, component))

    def _assert_rejected(self, resp, before: dict) -> None:
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["detail"], PROGRAM_FILTER_FIELD_REQUIRED_MESSAGE)
        self.assertEqual(self._stored(), before)

    # -- defaults -------------------------------------------------------------

    def test_absent_means_off(self) -> None:
        config = get_airtable_component_config(self.db, self.LINK)
        self.assertIs(config["programFilterEnabled"], False)
        self.assertIsNone(config["programFilterColumn"])
        resp = self.client.get(
            f"/data/airtable/component/{self.LINK}/config", headers=self._auth(self.EDITOR)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], False)
        self.assertIsNone(resp.json()["programFilterColumn"])

    def test_message_has_no_em_dash(self) -> None:
        self.assertNotIn("—", PROGRAM_FILTER_FIELD_REQUIRED_MESSAGE)

    # -- saving ---------------------------------------------------------------

    def test_on_with_a_field_in_one_request(self) -> None:
        resp = self._put({"programFilterEnabled": True, "programFilterColumn": "  Program  "})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], True)
        self.assertEqual(resp.json()["programFilterColumn"], "Program")
        stored = self._stored()
        self.assertIs(stored["programFilterEnabled"], True)
        self.assertEqual(stored["programFilterColumn"], "Program")

    def test_on_with_no_field_is_400_and_nothing_is_written(self) -> None:
        before = self._stored()
        for body in (
            {"programFilterEnabled": True},
            {"programFilterEnabled": True, "programFilterColumn": None},
            {"programFilterEnabled": True, "programFilterColumn": "   "},
        ):
            with self.subTest(body=body):
                self._assert_rejected(self._put(body), before)

    def test_rejection_drops_a_new_token_and_share_link_sent_with_it(self) -> None:
        before = self._stored()
        resp = self._put(
            {
                "programFilterEnabled": True,
                "pat": "patNEWTOKEN",
                "sourceUrl": "https://airtable.com/appNEW0000000000/tblNEW0000000000",
                "personalizeEnabled": True,
                "personalizeColumn": "Email",
            }
        )
        self._assert_rejected(resp, before)
        self.assertEqual(self._stored()["pat"], "fake-pat")
        self.assertEqual(self._stored()["sourceUrl"], FAKE_URL)

    def test_field_first_then_on(self) -> None:
        resp = self._put({"programFilterColumn": "Program"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], False)
        resp = self._put({"programFilterEnabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], True)
        self.assertEqual(resp.json()["programFilterColumn"], "Program")

    def test_on_first_then_field(self) -> None:
        # "On" alone with nothing stored is rejected (D9); the admin picks the
        # field, then the next save sends both and succeeds.
        before = self._stored()
        self._assert_rejected(self._put({"programFilterEnabled": True}), before)
        resp = self._put({"programFilterColumn": "Program"})
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self._put({"programFilterEnabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], True)
        self.assertEqual(resp.json()["programFilterColumn"], "Program")

    def test_clearing_the_field_while_on_is_400(self) -> None:
        self._put({"programFilterEnabled": True, "programFilterColumn": "Program"})
        before = self._stored()
        for column in (None, "", "  "):
            with self.subTest(column=column):
                self._assert_rejected(self._put({"programFilterColumn": column}), before)

    def test_turning_off_is_ok_and_keeps_the_field(self) -> None:
        self._put({"programFilterEnabled": True, "programFilterColumn": "Program"})
        resp = self._put({"programFilterEnabled": False})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], False)
        self.assertEqual(resp.json()["programFilterColumn"], "Program")

    def test_turning_off_while_clearing_the_field_is_ok(self) -> None:
        self._put({"programFilterEnabled": True, "programFilterColumn": "Program"})
        resp = self._put({"programFilterEnabled": False, "programFilterColumn": None})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], False)
        self.assertIsNone(resp.json()["programFilterColumn"])

    def test_explicit_null_enabled_is_off(self) -> None:
        resp = self._put({"programFilterEnabled": None})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], False)

    def test_update_without_either_setting_is_ok(self) -> None:
        resp = self._put({"personalizeEnabled": True, "personalizeColumn": "Email"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("programFilterEnabled", self._stored())

    def test_update_without_either_setting_is_ok_even_on_a_bad_stored_state(self) -> None:
        """A blank-field row already in the database (written before D9, or by
        hand) never blocks saving another setting; A3 blocks its rows."""
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        data = dict(_raw_component_data(self.db, component))
        data["programFilterEnabled"] = True
        data["programFilterColumn"] = None
        _write_component_data(self.db, component, data)
        self.db.commit()
        resp = self._put({"sourceUrl": FAKE_URL})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["programFilterEnabled"], True)

    def test_email_filter_is_unchanged_on_with_no_column(self) -> None:
        resp = self._put({"personalizeEnabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIs(resp.json()["personalizeEnabled"], True)

    # -- edit gate ------------------------------------------------------------

    def test_viewer_cannot_change_the_settings(self) -> None:
        before = self._stored()
        resp = self._put(
            {"programFilterEnabled": True, "programFilterColumn": "Program"}, email=self.VIEWER
        )
        # Can view, can't edit: 403 (tabs_v2.access_denied_to_http_exception).
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(self._stored(), before)

    def test_stranger_cannot_change_the_settings(self) -> None:
        before = self._stored()
        resp = self._put(
            {"programFilterEnabled": True, "programFilterColumn": "Program"},
            email="stranger@example.com",
        )
        # Can't even view: 404, indistinguishable from a missing component.
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._stored(), before)

    def test_real_admin_can_change_the_settings(self) -> None:
        seed_real_admin(self._session_factory, "admin@example.com")
        resp = self._put(
            {"programFilterEnabled": True, "programFilterColumn": "Program"}, email="admin@example.com"
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_unknown_field_is_a_422(self) -> None:
        resp = self._put({"programFilterFoo": True})
        self.assertEqual(resp.status_code, 422, resp.text)

    # -- preview bodies accept the settings (unused until PF-3) ---------------

    def test_preview_bodies_accept_the_settings(self) -> None:
        """Not a 422 (both models are extra="forbid"). A view-only caller
        gets PF-1's 404, which only happens after the body validated."""
        extra = {"programFilterEnabled": True, "programFilterColumn": "Program"}
        for path, body in (
            ("/data/airtable/component/preview", {"link": self.LINK, **extra}),
            (
                "/data/airtable/component/chart/preview",
                {"link": self.LINK, "groupField": "Name", "aggregation": "count", **extra},
            ),
        ):
            with self.subTest(path=path):
                resp = self.client.post(path, json=body, headers=self._auth(self.VIEWER))
                self.assertEqual(resp.status_code, 404, resp.text)

    # -- protection -----------------------------------------------------------

    def test_both_settings_are_protected_fields(self) -> None:
        self.assertIn("programFilterEnabled", AIRTABLE_PROTECTED_DATA_FIELDS)
        self.assertIn("programFilterColumn", AIRTABLE_PROTECTED_DATA_FIELDS)

    def _turn_on(self) -> None:
        resp = self._put({"programFilterEnabled": True, "programFilterColumn": "Program"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_canvas_save_cannot_change_the_settings(self) -> None:
        self._turn_on()
        content = {
            "schemaVersion": 2,
            "layout": [
                {"id": str(self.component_id), "x": 0, "y": 0, "w": 3, "h": 3, "type": AIRTABLE_WIDGET_TYPE}
            ],
            "widgets": {
                str(self.component_id): {
                    "type": AIRTABLE_WIDGET_TYPE,
                    "data": {
                        "programFilterEnabled": False,
                        "programFilterColumn": "Everyone",
                        "viewConfig": {"sort": "desc"},
                    },
                }
            },
        }
        self.assertIsNotNone(update_tab_content_v2(self.db, self.root["documentId"], content))
        stored = self._stored()
        self.assertIs(stored["programFilterEnabled"], True)
        self.assertEqual(stored["programFilterColumn"], "Program")
        # The unprotected half of the same payload is applied.
        self.assertEqual(stored["viewConfig"], {"sort": "desc"})

    def test_canvas_save_cannot_turn_it_on_for_a_widget_that_has_it_off(self) -> None:
        content = {
            "schemaVersion": 2,
            "layout": [
                {"id": str(self.component_id), "x": 0, "y": 0, "w": 3, "h": 3, "type": AIRTABLE_WIDGET_TYPE}
            ],
            "widgets": {
                str(self.component_id): {
                    "type": AIRTABLE_WIDGET_TYPE,
                    "data": {"programFilterEnabled": True, "programFilterColumn": "Program"},
                }
            },
        }
        self.assertIsNotNone(update_tab_content_v2(self.db, self.root["documentId"], content))
        stored = self._stored()
        self.assertNotIn("programFilterEnabled", stored)
        self.assertNotIn("programFilterColumn", stored)

    def test_canvas_save_drops_the_settings_on_a_new_widget(self) -> None:
        """A brand-new widget lands with no protected field set; the config
        PUT that follows the canvas save is the only way in."""
        layout = {"x": 0, "y": 0, "w": 3, "h": 3, "type": AIRTABLE_WIDGET_TYPE}
        content = {
            "schemaVersion": 2,
            "layout": [
                {"id": str(self.component_id), **layout},
                {"id": "new-pf2", **layout, "y": 3},
            ],
            "widgets": {
                str(self.component_id): {"type": AIRTABLE_WIDGET_TYPE, "data": {}},
                "new-pf2": {
                    "type": AIRTABLE_WIDGET_TYPE,
                    "link": "pf2-new-widget",
                    "data": {"programFilterEnabled": True, "programFilterColumn": "Program"},
                },
            },
        }
        self.assertIsNotNone(update_tab_content_v2(self.db, self.root["documentId"], content))
        self.db.expire_all()
        new = (
            self.db.query(ComponentV2)
            .filter(ComponentV2.gridstack_id == self.db.get(ComponentV2, self.component_id).gridstack_id)
            .filter(ComponentV2.id != self.component_id)
            .filter(ComponentV2.type == AIRTABLE_WIDGET_TYPE)
            .one()
        )
        stored = dict(_raw_component_data(self.db, new))
        self.assertNotIn("programFilterEnabled", stored)
        self.assertNotIn("programFilterColumn", stored)

    def test_single_component_save_cannot_change_the_settings(self) -> None:
        self._turn_on()
        resp = self.client.put(
            f"/v2/tabs/components/by-link/{self.LINK}/content",
            json={
                "data": {
                    "programFilterEnabled": False,
                    "programFilterColumn": "Everyone",
                    "viewConfig": {"sort": "asc"},
                }
            },
            headers=self._session_headers(self.EDITOR),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        stored = self._stored()
        self.assertIs(stored["programFilterEnabled"], True)
        self.assertEqual(stored["programFilterColumn"], "Program")
        self.assertEqual(stored["viewConfig"], {"sort": "asc"})


class ProgramFilterConfigNoKeyTests(pat_keys.NoKeyMixin, ProgramFilterConfigTests):
    """ProgramFilterConfigTests with no key and the flag on: tokens in clear."""


if __name__ == "__main__":
    unittest.main()
