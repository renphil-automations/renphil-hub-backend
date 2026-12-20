"""A person's First Name, Last Name, `name` and "Sync to Airtable" (middleware
plan §5.9, owner decision MW48).

The one rule: whenever the Hub itself sets both a First Name and a Last Name
on a person with no Airtable record, `users.name` is "First Last". The Hub
never splits a full name, and a person linked to Airtable keeps Airtable's
names.

* `TestNameHelpers`: `app/services/user_names.py`.
* `TestAddUser`: `POST /v2/rbac/admin/hub-users` (both names, `name` alone for
  an older client, the 422s, `send_to_airtable`, the response row).
* `TestAdminEdit`: `PATCH /v2/rbac/admin/hub-users/{user_id}` (names,
  `send_to_airtable`, 400 / 404 / 409 / 422 / 403).
* `TestSignIn`: `dependencies._ensure_hub_user` with Google's given and family
  name (new rows, existing rows, the callers that pass no names).
* `TestCallback`: `/auth/callback` hands Google's names to the row and never
  to the browser; `TokenResponse` keeps them out of its serialized form;
  `AuthService.handle_callback` reads them from the id token (Google's token
  exchange and id token verification stubbed, no network).
* `TestProfileUpdate`: `user_db_service.update_user_by_work_email`.

In-memory SQLite, same router fixture as test_default_assignment.py: the org
and the Hub Admin's `(hub_admin, all_scopes)` row are seeded straight into
the database.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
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
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-hub-user-names-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.config import get_settings  # noqa: E402
from app.db_v2.database import BaseV2, get_db_v2  # noqa: E402
from app.db_v2.models.role import RoleEdgeV2, RoleV2  # noqa: E402
from app.db_v2.models.role_assignment import RoleAssignmentV2  # noqa: E402
from app.db_v2.models.scope import ScopeV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.dependencies import _ensure_hub_user, get_auth_service  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models.airtable import UserUpdate  # noqa: E402
from app.models.auth import TokenResponse  # noqa: E402
from app.services import auth_service as auth_module  # noqa: E402
from app.services import user_db_service, user_names  # noqa: E402
from app.services.auth_service import AuthService  # noqa: E402

ADMIN_EMAIL = "admin@renphil.org"
MEMBER_EMAIL = "member@renphil.org"
GUEST_EMAIL = "guest@partner.example"
HUB_USERS = "/v2/rbac/admin/hub-users"
RECORD_ID = "recAAAAAAAAAAAAAA"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class HubUserNamesFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )

        @event.listens_for(self.engine, "connect")
        def _enable_fk(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        BaseV2.metadata.create_all(self.engine)
        self._session_factory = sessionmaker(bind=self.engine)
        self.db = self._session_factory()
        self._seed_org()

        self.app = create_app()
        self.app.dependency_overrides[get_db_v2] = lambda: (yield self._session_factory())
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def _seed_org(self) -> None:
        """Admin -> Member, plus "User" (the public role); All Scopes, and
        "Hub" (the public scope). The admin holds the literal admin pair; the
        member holds nothing."""
        db = self.db

        def role(key, name, public=False):
            row = RoleV2(key=key, name=name, is_public=public, is_system=False, created_at=_now())
            db.add(row)
            db.flush()
            return row.id

        def scope(key, name, universal=False, public=False):
            row = ScopeV2(
                key=key, name=name, is_universal=universal, is_public=public, is_system=False, created_at=_now()
            )
            db.add(row)
            db.flush()
            return row.id

        admin_role = role("hub_admin", "Admin")
        member = role("member", "Member")
        db.add(RoleEdgeV2(parent_role_id=admin_role, child_role_id=member, created_at=_now()))
        all_scopes = scope("all_scopes", "All Scopes", universal=True)
        self.user_role = role("any_role", "User", public=True)
        self.hub_scope = scope("any_scope", "Hub", public=True)

        admin_id = self.add_user(ADMIN_EMAIL, "admin")
        db.add(RoleAssignmentV2(user_id=admin_id, role_id=admin_role, scope_id=all_scopes, created_at=_now()))
        self.add_user(MEMBER_EMAIL, "member")
        db.commit()

    # -- helpers ------------------------------------------------------

    def add_user(self, email: str, name: str, **columns) -> int:
        columns.setdefault("has_signed_in", True)
        row = UserV2(work_email=email, name=name, created_at=_now(), updated_at=_now(), **columns)
        self.db.add(row)
        self.db.flush()
        return row.id

    def auth(self, email: str) -> dict:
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

    @property
    def admin(self) -> dict:
        return self.auth(ADMIN_EMAIL)

    def row(self, user_id: int) -> UserV2:
        self.db.expire_all()
        return self.db.get(UserV2, user_id)

    def row_for(self, email: str) -> UserV2 | None:
        self.db.expire_all()
        return self.db.query(UserV2).filter(UserV2.matches_email(email)).one_or_none()

    def names_of(self, user_id: int) -> tuple:
        row = self.row(user_id)
        return (row.name, row.first_name, row.last_name)

    def pairs_of(self, user_id: int) -> set[tuple[int, int]]:
        rows = self.db.query(RoleAssignmentV2).filter(RoleAssignmentV2.user_id == user_id).all()
        return {(r.role_id, r.scope_id) for r in rows}

    def create(self, **body):
        body.setdefault("email", GUEST_EMAIL)
        return self.client.post(HUB_USERS, json=body, headers=self.admin)

    def created(self, **body) -> dict:
        res = self.create(**body)
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()["data"]

    def patch(self, user_id: int, body: dict, headers: dict | None = None):
        return self.client.patch(f"{HUB_USERS}/{user_id}", json=body, headers=headers or self.admin)

    def patched(self, user_id: int, body: dict) -> dict:
        res = self.patch(user_id, body)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["data"]

    def listed(self, user_id: int) -> dict:
        res = self.client.get(HUB_USERS, headers=self.admin)
        self.assertEqual(res.status_code, 200, res.text)
        return next(row for row in res.json()["data"] if row["id"] == user_id)


# ---------------------------------------------------------
# app/services/user_names.py
# ---------------------------------------------------------


class TestNameHelpers(unittest.TestCase):
    def test_clean_trims_and_collapses_inner_spaces(self) -> None:
        self.assertEqual(user_names.clean("  Mary   Ann \t"), "Mary Ann")
        self.assertEqual(user_names.clean("Ada"), "Ada")

    def test_clean_reads_blank_and_non_text_as_none(self) -> None:
        for value in ("", "   ", "\t\n", None, 7, ["Ada"]):
            self.assertIsNone(user_names.clean(value), repr(value))

    def test_full_name_needs_both_parts(self) -> None:
        self.assertEqual(user_names.full_name(" Ada ", "  Lovelace"), "Ada Lovelace")
        self.assertEqual(user_names.full_name("Mary  Ann", "Van  Der Berg"), "Mary Ann Van Der Berg")
        for first, last in (("Ada", None), (None, "Lovelace"), ("Ada", "  "), ("", "Lovelace"), (None, None)):
            self.assertIsNone(user_names.full_name(first, last), (first, last))

    def test_has_both(self) -> None:
        self.assertTrue(user_names.has_both(SimpleNamespace(first_name="Ada", last_name="Lovelace")))
        self.assertFalse(user_names.has_both(SimpleNamespace(first_name="Ada", last_name=None)))
        self.assertFalse(user_names.has_both(SimpleNamespace(first_name=" ", last_name="Lovelace")))
        self.assertFalse(user_names.has_both(SimpleNamespace()))

    def test_apply_name_rule_sets_the_name_and_says_it_changed(self) -> None:
        user = SimpleNamespace(name="ada@x.example", first_name="Ada", last_name="Lovelace")
        self.assertTrue(user_names.apply_name_rule(user))
        self.assertEqual(user.name, "Ada Lovelace")
        self.assertFalse(user_names.apply_name_rule(user))
        self.assertEqual(user.name, "Ada Lovelace")

    def test_apply_name_rule_leaves_a_row_missing_a_part_alone(self) -> None:
        for first, last in (("Ada", None), (None, "Lovelace"), (None, None), ("Ada", "")):
            user = SimpleNamespace(name="Countess", first_name=first, last_name=last)
            self.assertFalse(user_names.apply_name_rule(user), (first, last))
            self.assertEqual(user.name, "Countess")

    def test_same_name_ignores_case_and_spaces(self) -> None:
        self.assertTrue(user_names.same_name("  ada   LOVELACE ", "Ada Lovelace"))
        self.assertFalse(user_names.same_name("Ada Lovelace", "Ada King"))
        self.assertFalse(user_names.same_name("AdaLovelace", "Ada Lovelace"))

    def test_same_name_is_false_when_either_side_is_blank(self) -> None:
        for a, b in ((None, None), ("", ""), ("Ada", None), (None, "Ada"), ("  ", "  ")):
            self.assertFalse(user_names.same_name(a, b), (a, b))


# ---------------------------------------------------------
# Add user
# ---------------------------------------------------------


class TestAddUser(HubUserNamesFixture):
    def test_both_names_make_the_name_first_last(self) -> None:
        data = self.created(first_name="Ada", last_name="Lovelace")
        self.assertEqual(data["name"], "Ada Lovelace")
        self.assertEqual((data["first_name"], data["last_name"]), ("Ada", "Lovelace"))
        self.assertEqual(self.names_of(data["id"]), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_the_response_row_carries_the_new_fields(self) -> None:
        data = self.created(first_name="Ada", last_name="Lovelace")
        self.assertEqual(data["email"], GUEST_EMAIL)
        self.assertIsNone(data["send_to_airtable"])
        self.assertIs(data["airtable_linked"], False)
        self.assertIs(data["has_signed_in"], False)

    def test_names_are_trimmed_and_inner_spaces_collapsed(self) -> None:
        data = self.created(first_name="  Mary   Ann ", last_name=" Van  Der Berg  ")
        self.assertEqual(self.names_of(data["id"]), ("Mary Ann Van Der Berg", "Mary Ann", "Van Der Berg"))

    def test_name_in_the_body_is_ignored_when_both_names_are_sent(self) -> None:
        data = self.created(name="The Countess", first_name="Ada", last_name="Lovelace")
        self.assertEqual(data["name"], "Ada Lovelace")
        self.assertEqual(self.row(data["id"]).name, "Ada Lovelace")

    def test_name_alone_is_accepted_and_is_never_split(self) -> None:
        data = self.created(name="Ada Lovelace")
        self.assertEqual(data["name"], "Ada Lovelace")
        self.assertIsNone(data["first_name"])
        self.assertIsNone(data["last_name"])
        self.assertEqual(self.names_of(data["id"]), ("Ada Lovelace", None, None))

    def test_one_name_without_the_other_is_a_422(self) -> None:
        for body in (
            {"first_name": "Ada"},
            {"last_name": "Lovelace"},
            {"first_name": "Ada", "name": "Ada Lovelace"},
            {"last_name": "Lovelace", "name": "Ada Lovelace"},
            {"first_name": "Ada", "last_name": None},
        ):
            res = self.create(**body)
            self.assertEqual(res.status_code, 422, f"{body}: {res.text}")
        self.assertIsNone(self.row_for(GUEST_EMAIL))

    def test_neither_names_nor_name_is_a_422(self) -> None:
        for body in ({}, {"name": None}, {"send_to_airtable": True}):
            res = self.create(**body)
            self.assertEqual(res.status_code, 422, f"{body}: {res.text}")
        self.assertIsNone(self.row_for(GUEST_EMAIL))

    def test_blank_values_are_a_422(self) -> None:
        for body in (
            {"first_name": "", "last_name": "Lovelace"},
            {"first_name": "Ada", "last_name": "   "},
            {"first_name": " \t ", "last_name": "  "},
            {"name": ""},
            {"name": "   "},
            {"name": "  ", "first_name": "Ada", "last_name": "Lovelace"},
        ):
            res = self.create(**body)
            self.assertEqual(res.status_code, 422, f"{body}: {res.text}")
        self.assertIsNone(self.row_for(GUEST_EMAIL))

    def test_send_to_airtable_is_stored_as_sent(self) -> None:
        for index, value in enumerate((True, False, None)):
            email = f"guest{index}@partner.example"
            data = self.created(email=email, first_name="Ada", last_name="Lovelace", send_to_airtable=value)
            self.assertIs(data["send_to_airtable"], value)
            self.assertIs(self.row(data["id"]).send_to_airtable, value)

    def test_send_to_airtable_omitted_is_not_decided(self) -> None:
        data = self.created(name="Ada Lovelace")
        self.assertIsNone(data["send_to_airtable"])
        self.assertIsNone(self.row(data["id"]).send_to_airtable)

    def test_send_to_airtable_must_be_a_boolean(self) -> None:
        for value in ("true", 1, 0, "on"):
            res = self.create(first_name="Ada", last_name="Lovelace", send_to_airtable=value)
            self.assertEqual(res.status_code, 422, f"{value!r}: {res.text}")
        self.assertIsNone(self.row_for(GUEST_EMAIL))

    def test_the_new_person_still_gets_the_default_assignment_and_has_not_signed_in(self) -> None:
        data = self.created(first_name="Ada", last_name="Lovelace", send_to_airtable=True)
        self.assertEqual(
            [(a["role_id"], a["scope_id"]) for a in data["assignments"]], [(self.user_role, self.hub_scope)]
        )
        self.assertFalse(self.row(data["id"]).has_signed_in)

    def test_an_existing_email_is_still_a_409(self) -> None:
        self.created(first_name="Ada", last_name="Lovelace")
        res = self.create(first_name="Ada", last_name="King")
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["detail"]["code"], "hub_user_exists")
        self.assertEqual(self.row_for(GUEST_EMAIL).name, "Ada Lovelace")

    def test_the_admin_list_carries_the_same_fields(self) -> None:
        data = self.created(first_name="Ada", last_name="Lovelace", send_to_airtable=False)
        linked_id = self.add_user("linked@renphil.org", "Grace Hopper", airtable_record_id=RECORD_ID)
        self.db.commit()
        row = self.listed(data["id"])
        self.assertEqual((row["first_name"], row["last_name"]), ("Ada", "Lovelace"))
        self.assertIs(row["send_to_airtable"], False)
        self.assertIs(row["airtable_linked"], False)
        self.assertIs(self.listed(linked_id)["airtable_linked"], True)

    def test_a_non_admin_is_refused(self) -> None:
        res = self.client.post(
            HUB_USERS,
            json={"email": GUEST_EMAIL, "first_name": "Ada", "last_name": "Lovelace"},
            headers=self.auth(MEMBER_EMAIL),
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertIsNone(self.row_for(GUEST_EMAIL))


# ---------------------------------------------------------
# The admin's edit
# ---------------------------------------------------------


class TestAdminEdit(HubUserNamesFixture):
    def setUp(self) -> None:
        super().setUp()
        self.guest_id = self.add_user(GUEST_EMAIL, "Guest", has_signed_in=False)
        self.db.commit()

    def test_both_names_make_the_name_first_last(self) -> None:
        data = self.patched(self.guest_id, {"first_name": "Ada", "last_name": "Lovelace"})
        self.assertEqual(data["id"], self.guest_id)
        self.assertEqual((data["name"], data["first_name"], data["last_name"]), ("Ada Lovelace", "Ada", "Lovelace"))
        self.assertEqual(self.names_of(self.guest_id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_names_are_trimmed_and_inner_spaces_collapsed(self) -> None:
        self.patched(self.guest_id, {"first_name": " Mary   Ann ", "last_name": "  Berg "})
        self.assertEqual(self.names_of(self.guest_id), ("Mary Ann Berg", "Mary Ann", "Berg"))

    def test_one_name_on_a_row_without_the_other_leaves_the_name_alone(self) -> None:
        data = self.patched(self.guest_id, {"first_name": "Ada"})
        self.assertEqual((data["name"], data["first_name"], data["last_name"]), ("Guest", "Ada", None))
        self.assertEqual(self.names_of(self.guest_id), ("Guest", "Ada", None))

        other_id = self.add_user("other@partner.example", "Other")
        self.db.commit()
        self.patched(other_id, {"last_name": "Lovelace"})
        self.assertEqual(self.names_of(other_id), ("Other", None, "Lovelace"))

    def test_the_second_name_completes_the_pair(self) -> None:
        self.patched(self.guest_id, {"first_name": "Ada"})
        data = self.patched(self.guest_id, {"last_name": "Lovelace"})
        self.assertEqual(data["name"], "Ada Lovelace")
        self.assertEqual(self.names_of(self.guest_id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_changing_one_of_two_names_renames_the_person(self) -> None:
        self.patched(self.guest_id, {"first_name": "Ada", "last_name": "Lovelace"})
        data = self.patched(self.guest_id, {"last_name": "King"})
        self.assertEqual(data["name"], "Ada King")
        self.assertEqual(self.names_of(self.guest_id), ("Ada King", "Ada", "King"))

    def test_send_to_airtable_on_off_and_not_decided(self) -> None:
        for value in (True, False, True, None):
            data = self.patched(self.guest_id, {"send_to_airtable": value})
            self.assertIs(data["send_to_airtable"], value)
            self.assertIs(self.row(self.guest_id).send_to_airtable, value)

    def test_send_to_airtable_alone_changes_no_name(self) -> None:
        self.patched(self.guest_id, {"send_to_airtable": True})
        self.assertEqual(self.names_of(self.guest_id), ("Guest", None, None))

    def test_send_to_airtable_alone_never_renames_a_person_with_both_names(self) -> None:
        user_id = self.add_user("other@partner.example", "The Countess", first_name="Ada", last_name="Lovelace")
        self.db.commit()
        self.patched(user_id, {"send_to_airtable": True})
        self.assertEqual(self.names_of(user_id), ("The Countess", "Ada", "Lovelace"))

    def test_a_names_edit_leaves_send_to_airtable_alone(self) -> None:
        self.patched(self.guest_id, {"send_to_airtable": False})
        data = self.patched(self.guest_id, {"first_name": "Ada", "last_name": "Lovelace"})
        self.assertIs(data["send_to_airtable"], False)
        self.assertIs(self.row(self.guest_id).send_to_airtable, False)

    def test_names_and_send_to_airtable_together(self) -> None:
        data = self.patched(self.guest_id, {"first_name": "Ada", "last_name": "Lovelace", "send_to_airtable": True})
        self.assertEqual(data["name"], "Ada Lovelace")
        self.assertIs(data["send_to_airtable"], True)

    def test_the_row_keeps_its_assignments_in_the_response(self) -> None:
        created = self.created(email="made@partner.example", first_name="Ada", last_name="Lovelace")
        data = self.patched(created["id"], {"last_name": "King"})
        self.assertEqual(
            [(a["role_id"], a["scope_id"]) for a in data["assignments"]], [(self.user_role, self.hub_scope)]
        )
        self.assertIs(data["airtable_linked"], False)

    def test_no_field_is_a_400(self) -> None:
        res = self.patch(self.guest_id, {})
        self.assertEqual(res.status_code, 400, res.text)

    def test_blank_or_null_names_are_a_422(self) -> None:
        for body in (
            {"first_name": ""},
            {"first_name": "   "},
            {"last_name": " \t "},
            {"first_name": None},
            {"last_name": None},
            {"first_name": "Ada", "last_name": None},
        ):
            res = self.patch(self.guest_id, body)
            self.assertEqual(res.status_code, 422, f"{body}: {res.text}")
        self.assertEqual(self.names_of(self.guest_id), ("Guest", None, None))

    def test_other_fields_and_wrong_types_are_a_422(self) -> None:
        for body in ({"name": "Ada Lovelace"}, {"email": "x@y.example"}, {"send_to_airtable": "yes"}, {"send_to_airtable": 1}):
            res = self.patch(self.guest_id, body)
            self.assertEqual(res.status_code, 422, f"{body}: {res.text}")
        self.assertEqual(self.names_of(self.guest_id), ("Guest", None, None))
        self.assertIsNone(self.row(self.guest_id).send_to_airtable)

    def test_no_such_user_is_a_404(self) -> None:
        res = self.patch(999999, {"first_name": "Ada", "last_name": "Lovelace"})
        self.assertEqual(res.status_code, 404, res.text)

    def test_a_deleted_person_is_a_409(self) -> None:
        row = self.row(self.guest_id)
        row.is_deleted = True
        row.deleted_at = _now()
        row.deleted_by = ADMIN_EMAIL
        self.db.commit()
        res = self.patch(self.guest_id, {"first_name": "Ada", "last_name": "Lovelace", "send_to_airtable": True})
        self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(res.json()["detail"]["code"], "hub_user_deleted")
        self.assertEqual(self.names_of(self.guest_id), ("Guest", None, None))
        self.assertIsNone(self.row(self.guest_id).send_to_airtable)

    def test_a_person_with_an_airtable_record_is_a_409(self) -> None:
        linked_id = self.add_user(
            "linked@renphil.org", "Grace B. Hopper", first_name="Grace", last_name="Hopper", airtable_record_id=RECORD_ID
        )
        self.db.commit()
        for body in ({"first_name": "Ada", "last_name": "Lovelace"}, {"send_to_airtable": True}, {"send_to_airtable": None}):
            res = self.patch(linked_id, body)
            self.assertEqual(res.status_code, 409, f"{body}: {res.text}")
            self.assertEqual(res.json()["detail"]["code"], "user_linked_to_airtable")
        self.assertEqual(self.names_of(linked_id), ("Grace B. Hopper", "Grace", "Hopper"))
        self.assertIsNone(self.row(linked_id).send_to_airtable)

    def test_the_refusal_messages_have_no_em_dash(self) -> None:
        linked_id = self.add_user("linked@renphil.org", "Grace Hopper", airtable_record_id=RECORD_ID)
        self.db.commit()
        res = self.patch(linked_id, {"send_to_airtable": True})
        self.assertNotIn("\u2014", res.json()["detail"]["message"])

    def test_a_non_admin_is_refused(self) -> None:
        res = self.patch(self.guest_id, {"first_name": "Ada", "last_name": "Lovelace"}, headers=self.auth(MEMBER_EMAIL))
        self.assertEqual(res.status_code, 403, res.text)
        self.assertEqual(self.names_of(self.guest_id), ("Guest", None, None))

    def test_no_token_is_refused(self) -> None:
        res = self.client.patch(f"{HUB_USERS}/{self.guest_id}", json={"send_to_airtable": True})
        self.assertIn(res.status_code, (401, 403), res.text)
        self.assertIsNone(self.row(self.guest_id).send_to_airtable)


# ---------------------------------------------------------
# Sign-in
# ---------------------------------------------------------


class TestSignIn(HubUserNamesFixture):
    def sign_in(self, email: str, name: str, first: str | None = None, last: str | None = None) -> UserV2:
        return _ensure_hub_user(
            self.db, email=email, name=name, allow_insert_external=True, first_name=first, last_name=last
        )

    # -- a new row ----------------------------------------------------

    def test_a_new_row_stores_both_names_and_is_named_first_last(self) -> None:
        user = self.sign_in(GUEST_EMAIL, "Ada Lovelace", "Ada", "Lovelace")
        self.assertEqual(self.names_of(user.id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_a_new_row_is_named_first_last_even_when_the_display_name_differs(self) -> None:
        user = self.sign_in(GUEST_EMAIL, "Countess of Lovelace", "Ada", "Lovelace")
        self.assertEqual(self.names_of(user.id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_a_new_row_stores_the_names_trimmed(self) -> None:
        user = self.sign_in(GUEST_EMAIL, "x", "  Mary  Ann ", " Berg ")
        self.assertEqual(self.names_of(user.id), ("Mary Ann Berg", "Mary Ann", "Berg"))

    def test_a_new_row_with_one_name_is_created_as_before(self) -> None:
        for index, (first, last) in enumerate((("Ada", None), (None, "Lovelace"), ("Ada", ""), ("  ", "Lovelace"))):
            user = self.sign_in(f"one{index}@partner.example", "Ada Lovelace", first, last)
            self.assertEqual(self.names_of(user.id), ("Ada Lovelace", None, None), (first, last))

    def test_a_new_row_with_no_names_takes_the_display_name_else_the_email(self) -> None:
        named = self.sign_in("named@partner.example", "  Ada Lovelace ")
        self.assertEqual(self.names_of(named.id), ("Ada Lovelace", None, None))
        unnamed = self.sign_in("unnamed@partner.example", "")
        self.assertEqual(self.names_of(unnamed.id), ("unnamed@partner.example", None, None))

    def test_a_new_row_is_signed_in_holds_the_default_pair_and_is_not_decided(self) -> None:
        user = self.sign_in(GUEST_EMAIL, "Ada Lovelace", "Ada", "Lovelace")
        row = self.row(user.id)
        self.assertTrue(row.has_signed_in)
        self.assertIsNone(row.send_to_airtable)
        self.assertIsNone(row.airtable_record_id)
        self.assertEqual(self.pairs_of(user.id), {(self.user_role, self.hub_scope)})

    def test_an_external_email_is_still_not_inserted_by_a_lazy_caller(self) -> None:
        self.assertIsNone(_ensure_hub_user(self.db, email=GUEST_EMAIL, name="Ada", first_name="Ada", last_name="Lovelace"))
        self.assertIsNone(self.row_for(GUEST_EMAIL))

    # -- an existing row ----------------------------------------------

    def test_an_existing_row_is_filled_when_first_last_reads_the_same_as_its_name(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "ada   LOVELACE", has_signed_in=False)
        self.db.commit()
        self.sign_in(GUEST_EMAIL, "Ada Lovelace", "Ada", "Lovelace")
        row = self.row(user_id)
        self.assertEqual((row.first_name, row.last_name), ("Ada", "Lovelace"))
        self.assertEqual(row.name, "ada   LOVELACE")
        self.assertTrue(row.has_signed_in)

    def test_an_already_signed_in_row_is_filled_too(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace", has_signed_in=True)
        self.db.commit()
        self.sign_in(GUEST_EMAIL, "Ada Lovelace", " Ada ", "Lovelace ")
        self.assertEqual(self.names_of(user_id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_an_existing_row_named_differently_is_not_filled(self) -> None:
        for index, name in enumerate(("Ada King", "Lovelace Ada", "Ada", "ada@partner.example", "AdaLovelace")):
            email = f"other{index}@partner.example"
            user_id = self.add_user(email, name, has_signed_in=False)
            self.db.commit()
            self.sign_in(email, "Ada Lovelace", "Ada", "Lovelace")
            self.assertEqual(self.names_of(user_id), (name, None, None))
            self.assertTrue(self.row(user_id).has_signed_in)

    def test_a_person_with_an_airtable_record_is_not_filled(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace", has_signed_in=False, airtable_record_id=RECORD_ID)
        self.db.commit()
        self.sign_in(GUEST_EMAIL, "Ada Lovelace", "Ada", "Lovelace")
        self.assertEqual(self.names_of(user_id), ("Ada Lovelace", None, None))
        self.assertTrue(self.row(user_id).has_signed_in)

    def test_a_row_that_already_has_a_name_part_is_not_filled(self) -> None:
        for index, parts in enumerate(({"first_name": "A."}, {"last_name": "L."}, {"first_name": "A.", "last_name": "L."})):
            email = f"part{index}@partner.example"
            user_id = self.add_user(email, "Ada Lovelace", **parts)
            self.db.commit()
            self.sign_in(email, "Ada Lovelace", "Ada", "Lovelace")
            self.assertEqual(
                self.names_of(user_id), ("Ada Lovelace", parts.get("first_name"), parts.get("last_name"))
            )

    def test_an_existing_row_is_not_filled_from_one_name(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace")
        self.db.commit()
        self.sign_in(GUEST_EMAIL, "Ada Lovelace", "Ada", None)
        self.sign_in(GUEST_EMAIL, "Ada Lovelace", None, "Lovelace")
        self.assertEqual(self.names_of(user_id), ("Ada Lovelace", None, None))

    def test_sign_in_never_renames_someone_with_both_names(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace", first_name="Ada", last_name="Lovelace")
        self.db.commit()
        self.sign_in(GUEST_EMAIL, "Augusta King", "Augusta", "King")
        self.assertEqual(self.names_of(user_id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_an_existing_row_gets_no_default_assignment(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace", has_signed_in=False)
        self.db.commit()
        self.sign_in(GUEST_EMAIL, "Ada Lovelace", "Ada", "Lovelace")
        self.assertEqual(self.pairs_of(user_id), set())

    # -- the callers that pass no names -------------------------------

    def test_a_caller_with_no_names_changes_no_names(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace", has_signed_in=False)
        self.db.commit()
        _ensure_hub_user(self.db, email=GUEST_EMAIL, name="Ada Lovelace")
        row = self.row(user_id)
        self.assertEqual((row.name, row.first_name, row.last_name), ("Ada Lovelace", None, None))
        self.assertTrue(row.has_signed_in)

    def test_a_first_authenticated_request_creates_the_row_without_names(self) -> None:
        email = f"new.person@{get_settings().allowed_email_domains[0]}"
        res = self.client.get("/v2/rbac/me/assignments", headers=self.auth(email))
        self.assertEqual(res.status_code, 200, res.text)
        row = self.row_for(email)
        self.assertEqual((row.name, row.first_name, row.last_name), ("new.person", None, None))
        self.assertTrue(row.has_signed_in)
        self.assertEqual(self.pairs_of(row.id), {(self.user_role, self.hub_scope)})


# ---------------------------------------------------------
# Google's names: the callback, the token shape, the id token
# ---------------------------------------------------------


class TestCallback(HubUserNamesFixture):
    REDIRECT = "http://localhost:5000/auth/callback"

    def callback(self, **token_fields):
        token_fields.setdefault("email", GUEST_EMAIL)
        token_fields.setdefault("name", "Ada Lovelace")

        async def handle_callback(code, state, db):
            return TokenResponse(access_token="t", picture=None, roles=[], **token_fields), self.REDIRECT

        self.app.dependency_overrides[get_auth_service] = lambda: SimpleNamespace(handle_callback=handle_callback)
        return self.client.get("/auth/callback", params={"code": "c", "state": "s"}, follow_redirects=False)

    def test_the_callback_gives_googles_names_to_a_new_row(self) -> None:
        res = self.callback(name="Countess of Lovelace", given_name="Ada", family_name="Lovelace")
        self.assertIn(res.status_code, (302, 307), res.text)
        row = self.row_for(GUEST_EMAIL)
        self.assertEqual((row.name, row.first_name, row.last_name), ("Ada Lovelace", "Ada", "Lovelace"))
        self.assertTrue(row.has_signed_in)

    def test_the_callback_fills_a_pre_registered_row_that_reads_the_same(self) -> None:
        created = self.created(name="Ada Lovelace")
        res = self.callback(given_name="Ada", family_name="Lovelace")
        self.assertIn(res.status_code, (302, 307), res.text)
        self.assertEqual(self.names_of(created["id"]), ("Ada Lovelace", "Ada", "Lovelace"))
        self.assertTrue(self.row(created["id"]).has_signed_in)

    def test_the_callback_without_names_creates_the_row_as_before(self) -> None:
        res = self.callback()
        self.assertIn(res.status_code, (302, 307), res.text)
        row = self.row_for(GUEST_EMAIL)
        self.assertEqual((row.name, row.first_name, row.last_name), ("Ada Lovelace", None, None))

    def test_the_redirect_never_carries_googles_names(self) -> None:
        res = self.callback(name="Countess", given_name="Ada", family_name="Lovelace")
        query = parse_qs(urlsplit(res.headers["location"]).query)
        self.assertEqual(query["name"], ["Countess"])
        self.assertNotIn("given_name", query)
        self.assertNotIn("family_name", query)
        self.assertNotIn("Lovelace", res.headers["location"])

    def test_token_response_keeps_the_names_out_of_its_serialized_form(self) -> None:
        token = TokenResponse(access_token="t", email=GUEST_EMAIL, name="Ada Lovelace", given_name="Ada", family_name="Lovelace")
        self.assertEqual((token.given_name, token.family_name), ("Ada", "Lovelace"))
        for dumped in (token.model_dump(), token.model_dump(mode="json"), token.model_dump(exclude_none=True)):
            self.assertNotIn("given_name", dumped)
            self.assertNotIn("family_name", dumped)
        self.assertNotIn("given_name", token.model_dump_json())
        self.assertNotIn("family_name", token.model_dump_json())

    def test_token_response_names_default_to_none(self) -> None:
        token = TokenResponse(access_token="t", email=GUEST_EMAIL, name="Ada Lovelace")
        self.assertIsNone(token.given_name)
        self.assertIsNone(token.family_name)

    def _handle_callback(self, id_info: dict) -> TokenResponse:
        """The real `handle_callback`, Google's token exchange and id token
        verification stubbed out (as in test_login_gate_hub_users.py)."""
        auth_module._pkce_store["state-names"] = ("verifier", self.REDIRECT)
        flow = MagicMock()
        flow.credentials = SimpleNamespace(id_token="id-token")
        with patch.object(auth_module, "build_oauth_flow", return_value=flow), patch.object(
            auth_module.google_id_token, "verify_oauth2_token", return_value=id_info
        ):
            token, _redirect = asyncio.run(AuthService(get_settings()).handle_callback("code", "state-names", self.db))
        return token

    def test_handle_callback_reads_the_names_from_the_id_token(self) -> None:
        self.add_user(GUEST_EMAIL, "Guest")
        self.db.commit()
        token = self._handle_callback(
            {"email": GUEST_EMAIL, "name": "Ada Lovelace", "given_name": "Ada", "family_name": "Lovelace"}
        )
        self.assertEqual((token.name, token.given_name, token.family_name), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_handle_callback_reads_missing_or_empty_names_as_none(self) -> None:
        self.add_user(GUEST_EMAIL, "Guest")
        self.db.commit()
        for id_info in (
            {"email": GUEST_EMAIL, "name": "Ada Lovelace"},
            {"email": GUEST_EMAIL, "name": "Ada Lovelace", "given_name": "", "family_name": ""},
        ):
            token = self._handle_callback(id_info)
            self.assertIsNone(token.given_name)
            self.assertIsNone(token.family_name)

    def test_handle_callback_passes_one_name_through_and_sign_in_ignores_it(self) -> None:
        self.add_user(GUEST_EMAIL, "Ada Lovelace")
        self.db.commit()
        token = self._handle_callback({"email": GUEST_EMAIL, "name": "Ada Lovelace", "given_name": "Ada"})
        self.assertEqual((token.given_name, token.family_name), ("Ada", None))
        res = self.callback(given_name=token.given_name, family_name=token.family_name)
        self.assertIn(res.status_code, (302, 307), res.text)
        row = self.row_for(GUEST_EMAIL)
        self.assertEqual((row.name, row.first_name, row.last_name), ("Ada Lovelace", None, None))


# ---------------------------------------------------------
# The profile update
# ---------------------------------------------------------


class TestProfileUpdate(HubUserNamesFixture):
    def update(self, email: str, **fields):
        return user_db_service.update_user_by_work_email(self.db, email, UserUpdate(**fields))

    def test_setting_both_names_renames_the_person(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Guest")
        self.db.commit()
        record = self.update(GUEST_EMAIL, first_name="Ada", last_name="Lovelace")
        self.assertEqual((record.name, record.first_name, record.last_name), ("Ada Lovelace", "Ada", "Lovelace"))
        self.assertEqual(self.names_of(user_id), ("Ada Lovelace", "Ada", "Lovelace"))

    def test_touching_one_name_when_the_other_is_set_renames_the_person(self) -> None:
        first_id = self.add_user(GUEST_EMAIL, "Guest", last_name="Lovelace")
        last_id = self.add_user("other@partner.example", "Other", first_name="Grace")
        self.db.commit()
        self.update(GUEST_EMAIL, first_name="Ada")
        self.update("other@partner.example", last_name="Hopper")
        self.assertEqual(self.names_of(first_id), ("Ada Lovelace", "Ada", "Lovelace"))
        self.assertEqual(self.names_of(last_id), ("Grace Hopper", "Grace", "Hopper"))

    def test_the_names_are_stored_trimmed(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Guest")
        self.db.commit()
        self.update(GUEST_EMAIL, first_name="  Ada ", last_name="Love   lace")
        self.assertEqual(self.names_of(user_id), ("Ada Love lace", "Ada", "Love lace"))

    def test_one_name_without_the_other_leaves_the_name_alone(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Guest")
        self.db.commit()
        self.update(GUEST_EMAIL, first_name="Ada")
        self.assertEqual(self.names_of(user_id), ("Guest", "Ada", None))

    def test_a_linked_persons_name_is_not_touched(self) -> None:
        user_id = self.add_user(
            GUEST_EMAIL, "Grace B. Hopper", first_name="Grace", last_name="Hopper", airtable_record_id=RECORD_ID
        )
        self.db.commit()
        self.update(GUEST_EMAIL, first_name="Ada", last_name="Lovelace")
        self.assertEqual(self.row(user_id).name, "Grace B. Hopper")

    def test_an_update_that_touches_neither_name_leaves_the_name_alone(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "The Countess", first_name="Ada", last_name="Lovelace")
        self.db.commit()
        self.update(GUEST_EMAIL, bio="Wrote the first program.", position="Analyst")
        self.assertEqual(self.names_of(user_id), ("The Countess", "Ada", "Lovelace"))

    def test_an_update_that_sets_the_name_itself_keeps_that_name(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Guest")
        self.db.commit()
        self.update(GUEST_EMAIL, name="The Countess", first_name="Ada", last_name="Lovelace")
        self.assertEqual(self.names_of(user_id), ("The Countess", "Ada", "Lovelace"))

    def test_a_name_only_update_is_stored_as_sent(self) -> None:
        user_id = self.add_user(GUEST_EMAIL, "Ada Lovelace", first_name="Ada", last_name="Lovelace")
        self.db.commit()
        self.update(GUEST_EMAIL, name="The Countess")
        self.assertEqual(self.names_of(user_id), ("The Countess", "Ada", "Lovelace"))


if __name__ == "__main__":
    unittest.main()
