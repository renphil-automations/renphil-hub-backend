"""P2 of plan_airtable_pat_encryption_2026-12-08.md: the wiring.

The module runs with an encryption key (`_pat_keys.module_key_fixtures`);
`*NoKeyTests` classes re-run a class with no key and the flag on (every
deployed environment after P5), where tokens stay in clear.

* `WritePathTests`: the config PUT (§4.2): a new token is stored encrypted,
  the same token resent changes nothing, a new one is re-encrypted and
  stamped, `null` clears, an unreadable stored value is replaced on re-entry,
  a legacy clear value is never re-encrypted by an unrelated save.
* `EncryptedInputTests`: an incoming `enc:` token is a 400 (config PUT and
  the caller-token endpoints), before any Airtable call, nothing written.
* `ReadPathTests`: the config view (`hasPat`, `patHint`, `patUnreadable`,
  D4, D8), the bundle and `get_airtable_pat_for_component`, the flag.
* `UnreadableTests`: a value encrypted with another key: config view D8
  state, rows / preview give the existing "no access token" 400, no 500,
  one error log per component.
* `CopyThroughTests`: canvas save and `update_component_content` keep the
  ciphertext byte for byte, the persistence signature does not move.
* `FieldIdSyncTests`: `sync_field_ids` reads with the clear token and writes
  the ciphertext back unchanged.
* `TripwireTests`: `AirtableService` refuses an `enc:` token at every entry.
* `LeakTests`: no response, log record or exception carries a token, a
  ciphertext or a key.

Airtable is never called. In-memory SQLite, same fixture convention as
`test_airtable_field_id_sync.py`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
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
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-airtable-pat-encryption-tests-only")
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
from app.helpers import secret_box  # noqa: E402
from app.helpers.airtable_field_ids import FIELD_NAMES_KEY, FieldInfo, FieldList  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import airtable_service as airtable_service_module  # noqa: E402
from app.services import gridstack_service as gs  # noqa: E402
from app.services.airtable_field_id_sync import (  # noqa: E402
    CONVERTED,
    FAILED,
    SyncTrigger,
    sync_field_ids,
)
from app.services.airtable_service import AirtableService, EncryptedTokenError  # noqa: E402
from app.services.edit_lock_service import acquire  # noqa: E402
from app.services.nav_tab_service import create_nav_tab_v2, get_nav_tab_by_document_id  # noqa: E402
from tests import _pat_keys as keys  # noqa: E402

setUpModule, tearDownModule = keys.module_key_fixtures()

URL = "https://airtable.com/appFAKE00000000AA/tblFAKE00000000BB/viwFAKE00000000CC"
NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
TOKEN = "patENCTEST0001.secretpart0123456789abcdef"
NEW_TOKEN = "patENCTEST0002.othersecret9876543210fedcba"
HINT = "patENCTEST0001"
CONVERSION_ON = {"AIRTABLE_FIELD_ID_CONVERSION": "true"}
CONVERSION_OFF = {"AIRTABLE_FIELD_ID_CONVERSION": "false"}
SECRET_BOX_LOGGER = "app.helpers.secret_box"


def fid(tag: str) -> str:
    return ("fld" + tag + "0" * 14)[:17]


NAME, STATUS, EMAIL = fid("Name"), fid("Status"), fid("Email")
FULL = FieldList(FieldInfo(id=f, name=n) for f, n in ((NAME, "Name"), (STATUS, "Status"), (EMAIL, "Email")))
RECORD = {NAME: ["Name"], STATUS: ["Status"], EMAIL: ["Email"]}


def widget_data(**extra) -> dict:
    """A Table holding names, no token yet."""
    return {
        "title": "Grants",
        "sourceUrl": URL,
        "selectedColumns": ["Name", "Status"],
        "filters": [],
        "personalizeEnabled": False,
        **extra,
    }


class _Fixture(unittest.TestCase):
    LINK = "pat-widget"
    EDITOR = "editor@example.com"

    def setUp(self) -> None:
        patcher = mock.patch.dict(
            os.environ, {"ALLOWED_EMAIL_DOMAIN": "renphil.org,example.com", **CONVERSION_OFF}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        secret_box.reset_log_state()
        self.addCleanup(secret_box.reset_log_state)
        super().setUp()

        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        BaseV2.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self._session_factory = sessionmaker(bind=self.engine)
        self.db = self._session_factory()
        self.addCleanup(self.db.close)
        self.db.add(HubV2(document_id="hub-doc"))
        self.db.commit()

        nav = create_nav_tab_v2(self.db, title="Nav PAT")
        self.nav_id = get_nav_tab_by_document_id(self.db, nav["documentId"]).id
        self.root = gs.create_tab_v2(self.db, title="Root PAT", nav_tab_id=self.nav_id)
        self.root_tab_id = (
            self.db.query(TabV2).filter(TabV2.document_id == self.root["documentId"]).first().id
        )
        self.gridstack = (
            self.db.query(GridstackV2)
            .filter(GridstackV2.parent_tab_id == self.root_tab_id, GridstackV2.parent_id.is_(None))
            .first()
        )
        self.component_id = self._widget(self.LINK, widget_data())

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

        p = mock.patch("app.routers.airtable._warm_after_config_save")
        p.start()
        self.addCleanup(p.stop)
        # Each patcher stopped on its own: `mock.patch.stopall` would also
        # stop the module-level key patcher.
        p = mock.patch(
            "app.services.airtable_service.AirtableService.check_schema_permission",
            return_value=True,
        )
        self.schema_check = p.start()
        self.addCleanup(p.stop)
        self.reader = mock.AsyncMock(return_value=(None, "failed"))
        p = mock.patch(
            "app.services.airtable_service.AirtableService.read_field_list_for_sync", self.reader
        )
        p.start()
        self.addCleanup(p.stop)

    # ── helpers ──────────────────────────────────────────────────────────

    def _widget(self, link: str, data: dict | None, *, type_: str = gs.AIRTABLE_WIDGET_TYPE) -> int:
        component = ComponentV2(link=link, title=link, type=type_, gridstack_id=self.gridstack.id)
        self.db.add(component)
        self.db.commit()
        if data is not None:
            gs._write_component_data(self.db, component, data)
            self.db.commit()
        return component.id

    def _stored(self, link: str | None = None) -> dict:
        """The stored blob, read back in a FRESH session (a missing commit
        or rollback can't hide behind this test's own session)."""
        db = self._session_factory()
        try:
            component = db.query(ComponentV2).filter(ComponentV2.link == (link or self.LINK)).first()
            return dict(gs._raw_component_data(db, component))
        finally:
            db.close()

    def _set_stored(self, data: dict, link: str | None = None) -> None:
        component = self.db.query(ComponentV2).filter(ComponentV2.link == (link or self.LINK)).first()
        gs._write_component_data(self.db, component, data)
        self.db.commit()
        self.db.expire_all()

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

    def _get_config(self):
        return self.client.get(f"/data/airtable/component/{self.LINK}/config", headers=self._auth())


# ══════════════════════════════════════════════════════════════════════
#   Write path (§4.2)
# ══════════════════════════════════════════════════════════════════════


class WritePathTests(_Fixture):
    """Mode-aware: re-run with no key by `WritePathNoKeyTests`."""

    def test_a_new_token_is_stored_encrypted(self) -> None:
        resp = self._put({"pat": f"  {TOKEN}  "})
        self.assertEqual(resp.status_code, 200, resp.text)
        stored = self._stored()
        keys.assert_stored_token(self, stored["pat"], TOKEN)
        if keys.key_configured():
            kid = secret_box.key_id(keys.TEST_KEY)
            self.assertTrue(stored["pat"].startswith(f"enc:v1:{kid}:"))
        self.assertTrue(stored["patUpdatedAt"])
        body = resp.json()
        self.assertTrue(body["hasPat"])
        self.assertEqual(body["patHint"], HINT)
        self.assertFalse(body["patUnreadable"])

    def test_the_same_token_resent_changes_nothing(self) -> None:
        self._put({"pat": TOKEN})
        # A record the token read (the sync got no answer here, so plant it).
        first = self._stored()
        self._set_stored({**first, FIELD_NAMES_KEY: RECORD})
        before = self._stored()
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        signature = gs._component_persistence_signature(self.db, component)
        for body in ({"pat": TOKEN}, {"pat": f" {TOKEN} "}, {"pat": TOKEN, "sourceUrl": URL}):
            with self.subTest(body=list(body)):
                resp = self._put(body)
                self.assertEqual(resp.status_code, 200, resp.text)
                after = self._stored()
                self.assertEqual(after["pat"], before["pat"], "stored bytes changed")
                self.assertEqual(after["patUpdatedAt"], before["patUpdatedAt"])
                self.assertEqual(after[FIELD_NAMES_KEY], RECORD, "fieldNames dropped")
                self.db.expire_all()
                self.assertEqual(gs._component_persistence_signature(self.db, component), signature)
        # The field-ID sync was told the token did not change.
        self.assertFalse(self.reader.await_args.kwargs["token_changed"])

    def test_a_blank_token_keeps_the_stored_one(self) -> None:
        self._put({"pat": TOKEN})
        before = self._stored()
        for blank in ("", "   "):
            self._put({"pat": blank})
            self.assertEqual(self._stored()["pat"], before["pat"])

    def test_a_new_token_is_re_encrypted_and_stamped(self) -> None:
        self._put({"pat": TOKEN})
        first = self._stored()
        self._set_stored({**first, FIELD_NAMES_KEY: RECORD})
        # Within the edit lock's TTL (the session check reads the same clock).
        later = datetime.now(timezone.utc) + timedelta(minutes=5)
        with mock.patch.object(gs, "_utc_now", return_value=later):
            resp = self._put({"pat": NEW_TOKEN})
        self.assertEqual(resp.status_code, 200, resp.text)
        stored = self._stored()
        keys.assert_stored_token(self, stored["pat"], NEW_TOKEN)
        self.assertNotEqual(stored["pat"], first["pat"])
        self.assertEqual(stored["patUpdatedAt"], later.isoformat())
        # A widget holding names drops the old token's record.
        self.assertNotIn(FIELD_NAMES_KEY, stored)
        self.assertTrue(self.reader.await_args.kwargs["token_changed"])
        self.assertEqual(resp.json()["patHint"], "patENCTEST0002")

    def test_null_clears_the_token_and_its_stamp(self) -> None:
        self._put({"pat": TOKEN})
        resp = self._put({"pat": None})
        self.assertEqual(resp.status_code, 200, resp.text)
        stored = self._stored()
        self.assertNotIn("pat", stored)
        self.assertNotIn("patUpdatedAt", stored)
        self.assertFalse(resp.json()["hasPat"])
        self.assertIsNone(resp.json()["patHint"])
        self.assertFalse(resp.json()["patUnreadable"])

    def test_a_legacy_clear_value_is_not_re_encrypted_by_other_saves(self) -> None:
        self._set_stored(widget_data(pat=TOKEN, patUpdatedAt="2026-01-01T00:00:00+00:00"))
        for body in ({"personalizeEnabled": True}, {"pat": TOKEN}, {"pat": ""}):
            with self.subTest(body=body):
                self.assertEqual(self._put(body).status_code, 200)
                stored = self._stored()
                self.assertEqual(stored["pat"], TOKEN)
                self.assertEqual(stored["patUpdatedAt"], "2026-01-01T00:00:00+00:00")

    def test_the_service_write_reads_back_in_a_fresh_session(self) -> None:
        gs.update_airtable_component_config(self.db, self.LINK, pat=TOKEN)
        keys.assert_stored_token(self, self._stored()["pat"], TOKEN)


class WritePathNoKeyTests(keys.NoKeyMixin, WritePathTests):
    """No key, flag on: today's behaviour, the token is stored in clear."""

    def test_the_token_is_stored_in_clear(self) -> None:
        self._put({"pat": TOKEN})
        self.assertEqual(self._stored()["pat"], TOKEN)


class EncryptedWriteTests(_Fixture):
    """Key-only behaviour of the write path."""

    def test_an_unreadable_stored_value_is_replaced_by_re_entry(self) -> None:
        other = keys.encrypt_for_test(TOKEN, keys.OTHER_KEY)
        self._set_stored(widget_data(pat=other, patUpdatedAt="2026-01-01T00:00:00+00:00"))
        with self.assertLogs(SECRET_BOX_LOGGER, level="ERROR"):
            resp = self._put({"pat": TOKEN})
        self.assertEqual(resp.status_code, 200, resp.text)
        stored = self._stored()
        keys.assert_stored_token(self, stored["pat"], TOKEN)
        self.assertEqual(secret_box.stored_key_id(stored["pat"]), secret_box.key_id(keys.TEST_KEY))
        self.assertNotEqual(stored["patUpdatedAt"], "2026-01-01T00:00:00+00:00")
        self.assertFalse(resp.json()["patUnreadable"])
        self.assertTrue(self.reader.await_args.kwargs["token_changed"])

    def test_two_writes_of_new_tokens_never_share_ciphertext(self) -> None:
        self._put({"pat": TOKEN})
        one = self._stored()["pat"]
        self._put({"pat": None})
        self._put({"pat": TOKEN})
        self.assertNotEqual(self._stored()["pat"], one)


# ══════════════════════════════════════════════════════════════════════
#   Incoming `enc:` tokens (§4.2, owner 2026-12-08: caller tokens too)
# ══════════════════════════════════════════════════════════════════════


class EncryptedInputTests(_Fixture):
    def _enc_values(self) -> list[str]:
        return [
            keys.encrypt_for_test(NEW_TOKEN),
            keys.encrypt_for_test(NEW_TOKEN, keys.OTHER_KEY),
            "enc:v1:garbage",
            "  enc:anything",
        ]

    def test_the_config_put_rejects_it_and_writes_nothing(self) -> None:
        self._put({"pat": TOKEN})
        before = self._stored()
        self.schema_check.reset_mock()
        for value in self._enc_values():
            for extra in ({}, {"programFilterEnabled": True, "programFilterColumn": "Status"},
                          {"personalizeEnabled": True, "sourceUrl": URL}):
                with self.subTest(value=value[:12], extra=list(extra)):
                    resp = self._put({"pat": value, **extra})
                    self.assertEqual(resp.status_code, 400, resp.text)
                    detail = resp.json()["detail"]
                    self.assertEqual(detail, gs.ENCRYPTED_TOKEN_INPUT_MESSAGE)
                    self.assertNotIn(value.strip(), resp.text)
                    self.assertEqual(self._stored(), before)
        # Airtable was never asked about the ciphertext.
        self.schema_check.assert_not_called()

    def test_the_service_rejects_it_before_writing(self) -> None:
        self._put({"pat": TOKEN})
        before = self._stored()
        for value in self._enc_values():
            with self.subTest(value=value[:12]):
                with self.assertRaises(ValueError) as caught:
                    gs.update_airtable_component_config(
                        self.db, self.LINK, pat=value, personalize_enabled=True
                    )
                self.assertNotIn(value.strip(), str(caught.exception))
                self.assertEqual(self._stored(), before)

    def test_the_message_has_no_em_dash(self) -> None:
        self.assertNotIn("—", gs.ENCRYPTED_TOKEN_INPUT_MESSAGE)

    def test_caller_token_endpoints_reject_it(self) -> None:
        enc = keys.encrypt_for_test(NEW_TOKEN)
        with mock.patch.object(AirtableService, "preview_from_url") as preview_from_url, \
                mock.patch.object(AirtableService, "preview_widget_config") as preview_config, \
                mock.patch.object(AirtableService, "preview_widget_chart") as preview_chart:
            responses = {
                "GET /airtable/preview": self.client.get(
                    "/data/airtable/preview", params={"url": URL},
                    headers={**self._auth(), "X-Airtable-PAT": enc},
                ),
                "POST /airtable/component/preview": self.client.post(
                    "/data/airtable/component/preview",
                    json={"pat": enc, "sourceUrl": URL},
                    headers=self._auth(),
                ),
                "POST /airtable/component/chart/preview": self.client.post(
                    "/data/airtable/component/chart/preview",
                    json={"pat": enc, "sourceUrl": URL, "aggregation": "count"},
                    headers=self._auth(),
                ),
            }
        for name, resp in responses.items():
            with self.subTest(endpoint=name):
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertEqual(resp.json()["detail"], gs.ENCRYPTED_TOKEN_INPUT_MESSAGE)
                self.assertNotIn(enc, resp.text)
        for service_call in (preview_from_url, preview_config, preview_chart):
            service_call.assert_not_called()


# ══════════════════════════════════════════════════════════════════════
#   Reads (§4.3)
# ══════════════════════════════════════════════════════════════════════


class ReadPathTests(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.stored = keys.encrypt_for_test(TOKEN)
        self._set_stored(widget_data(pat=self.stored, patUpdatedAt="2026-12-01T00:00:00+00:00"))

    def test_the_config_view_reports_on_the_decrypted_token(self) -> None:
        resp = self._get_config()
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["hasPat"])
        # pat<id> of the clear token, not a digest of the ciphertext.
        self.assertEqual(body["patHint"], HINT)
        self.assertFalse(body["patUnreadable"])
        self.assertEqual(body["patUpdatedAt"], "2026-12-01T00:00:00+00:00")

    def test_the_bundle_and_the_accessor_decrypt(self) -> None:
        bundle = gs.get_airtable_component_bundle(self.db, self.LINK)
        self.assertEqual(bundle.pat, TOKEN)
        self.assertEqual(bundle.config["patHint"], HINT)
        self.assertFalse(bundle.config["patUnreadable"])
        self.assertTrue(bundle.data["hasPat"])
        self.assertNotIn("pat", bundle.data)
        self.assertEqual(gs.get_airtable_pat_for_component(self.db, self.LINK), TOKEN)

    def test_the_views_need_a_context(self) -> None:
        raw = self._stored()
        with self.assertRaises(TypeError):
            gs._airtable_pat_view(raw)  # type: ignore[call-arg]
        self.assertEqual(gs._airtable_pat_view(raw, context="component 1"), TOKEN)

    def test_the_sanitised_data_says_has_pat_without_decrypting(self) -> None:
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        with mock.patch.object(secret_box, "read_secret", side_effect=AssertionError("decrypted")):
            data = gs._sanitised_component_data(component, self._stored())
        self.assertTrue(data["hasPat"])
        self.assertNotIn("pat", data)

    def test_a_legacy_clear_value_reads_with_the_flag_on_only(self) -> None:
        self._set_stored(widget_data(pat=TOKEN))
        self.assertEqual(gs.get_airtable_pat_for_component(self.db, self.LINK), TOKEN)
        self.assertEqual(self._get_config().json()["patHint"], HINT)
        with mock.patch.dict(os.environ, keys.key_env(allow_clear=False)), \
                self.assertLogs(SECRET_BOX_LOGGER, level="ERROR") as logs:
            self.assertIsNone(gs.get_airtable_pat_for_component(self.db, self.LINK))
            body = self._get_config().json()
        self.assertTrue(body["hasPat"])
        self.assertTrue(body["patUnreadable"])
        self.assertIsNone(body["patHint"])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("AIRTABLE_PAT_ALLOW_CLEAR is off", logs.records[0].getMessage())

    def test_a_ciphertext_with_the_flag_off_still_reads(self) -> None:
        with mock.patch.dict(os.environ, keys.key_env(allow_clear=False)):
            self.assertEqual(gs.get_airtable_pat_for_component(self.db, self.LINK), TOKEN)

    def test_no_token_reads_as_before(self) -> None:
        self._set_stored(widget_data())
        body = self._get_config().json()
        self.assertFalse(body["hasPat"])
        self.assertIsNone(body["patHint"])
        self.assertFalse(body["patUnreadable"])
        self.assertIsNone(gs.get_airtable_pat_for_component(self.db, self.LINK))


class ReadPathNoKeyTests(keys.NoKeyMixin, _Fixture):
    """No key, flag on: clear values read exactly as today; a ciphertext
    (only possible after a migration) is unreadable, never sent onward."""

    def test_a_clear_value_reads_as_today(self) -> None:
        self._set_stored(widget_data(pat=f" {TOKEN} "))
        self.assertEqual(gs.get_airtable_pat_for_component(self.db, self.LINK), TOKEN)
        body = self._get_config().json()
        self.assertEqual((body["hasPat"], body["patHint"], body["patUnreadable"]), (True, HINT, False))
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        self.assertEqual(
            gs._airtable_config_view(component, self._stored())["patHint"], gs._pat_hint(TOKEN)
        )

    def test_a_ciphertext_is_unreadable_without_a_key(self) -> None:
        self._set_stored(widget_data(pat=keys.encrypt_for_test(TOKEN)))
        with self.assertLogs(SECRET_BOX_LOGGER, level="ERROR"):
            self.assertIsNone(gs.get_airtable_pat_for_component(self.db, self.LINK))
        self.assertTrue(self._get_config().json()["patUnreadable"])


# ══════════════════════════════════════════════════════════════════════
#   Unreadable values (D4, D8)
# ══════════════════════════════════════════════════════════════════════


class UnreadableTests(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.stored = keys.encrypt_for_test(TOKEN, keys.OTHER_KEY)
        self._set_stored(widget_data(pat=self.stored))

    def test_the_d8_state_and_the_existing_no_token_400_once_logged(self) -> None:
        with self.assertLogs(SECRET_BOX_LOGGER, level="ERROR") as logs, \
                mock.patch.object(airtable_service_module, "Api") as api:
            config = self._get_config()
            rows = self.client.get(f"/data/airtable/component/{self.LINK}/rows", headers=self._auth())
            preview = self.client.post(
                "/data/airtable/component/preview", json={"link": self.LINK}, headers=self._auth()
            )
            again = self._get_config()
        self.assertEqual(config.status_code, 200, config.text)
        body = config.json()
        self.assertTrue(body["hasPat"])
        self.assertTrue(body["patUnreadable"])
        self.assertIsNone(body["patHint"])
        self.assertEqual(again.json(), body)
        for resp in (rows, preview):
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["detail"], "This Airtable widget has no access token configured")
        api.assert_not_called()
        # Once per component per process, naming the component and the key id.
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertIn(f"component {self.component_id}", message)
        self.assertIn(secret_box.key_id(keys.OTHER_KEY), message)
        keys.assert_no_secret(self, message, keys.secrets_of(TOKEN, self.stored), "log")

    def test_a_second_component_logs_its_own_line(self) -> None:
        self._widget("pat-widget-2", widget_data(pat=keys.encrypt_for_test(NEW_TOKEN, keys.OTHER_KEY)))
        with self.assertLogs(SECRET_BOX_LOGGER, level="ERROR") as logs:
            for link in (self.LINK, "pat-widget-2", self.LINK, "pat-widget-2"):
                self.assertIsNone(gs.get_airtable_pat_for_component(self.db, link))
        self.assertEqual(len(logs.records), 2)

    def test_the_sanitised_data_still_says_has_pat(self) -> None:
        bundle = gs.get_airtable_component_bundle(self.db, self.LINK)
        self.assertIsNone(bundle.pat)
        self.assertTrue(bundle.data["hasPat"])

    def test_corrupt_and_malformed_values_too(self) -> None:
        good = keys.encrypt_for_test(TOKEN)
        for bad in (good[:-6], "enc:v1:zz:abc", "enc:v9:00000000:abc"):
            with self.subTest(bad=bad[:12]):
                self._set_stored(widget_data(pat=bad))
                secret_box.reset_log_state()
                with self.assertLogs(SECRET_BOX_LOGGER, level="ERROR"):
                    body = self._get_config().json()
                self.assertEqual((body["hasPat"], body["patUnreadable"], body["patHint"]), (True, True, None))


# ══════════════════════════════════════════════════════════════════════
#   Paths that copy the stored value through (§4.4)
# ══════════════════════════════════════════════════════════════════════


class CopyThroughTests(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self._put({"pat": TOKEN})
        self.ciphertext = self._stored()["pat"]

    def _save(self, data: dict):
        layout = {"x": 0, "y": 0, "w": 3, "h": 3, "type": gs.AIRTABLE_WIDGET_TYPE}
        widgets = {str(self.component_id): {"type": gs.AIRTABLE_WIDGET_TYPE, "title": self.LINK, "data": data}}
        content = {
            "schemaVersion": 2,
            "layout": [{"id": key, **layout} for key in widgets],
            "widgets": widgets,
        }
        return gs.update_tab_content_v2(self.db, self.root["documentId"], content)

    def test_a_canvas_save_keeps_the_ciphertext_and_the_signature(self) -> None:
        client_data = {k: v for k, v in self._stored().items() if k not in gs.AIRTABLE_PROTECTED_DATA_FIELDS}
        self._save(client_data)  # settle the layout
        component = self.db.query(ComponentV2).filter(ComponentV2.link == self.LINK).first()
        self.db.expire_all()
        before = gs._component_persistence_signature(self.db, component)
        for forged in (None, "patEVIL.forged", keys.encrypt_for_test(NEW_TOKEN), ""):
            with self.subTest(forged=(forged or "")[:10]):
                data = dict(client_data, hasPat=True)
                if forged is not None:
                    data["pat"] = forged
                response = self._save(data)
                self.assertEqual(self._stored()["pat"], self.ciphertext)
                self.db.expire_all()
                self.assertEqual(gs._component_persistence_signature(self.db, component), before)
                keys.assert_no_secret(
                    self, json.dumps(response, default=str),
                    keys.secrets_of(TOKEN, self.ciphertext), "canvas save response",
                )

    def test_the_component_content_write_keeps_the_ciphertext(self) -> None:
        for forged in (None, "patEVIL.forged", keys.encrypt_for_test(NEW_TOKEN)):
            with self.subTest(forged=(forged or "")[:10]):
                data = {k: v for k, v in self._stored().items() if k != "pat"}
                data["title"] = f"Renamed {forged is None}"
                if forged is not None:
                    data["pat"] = forged
                gs.update_component_content(self.db, self.LINK, data=data)
                self.assertEqual(self._stored()["pat"], self.ciphertext)

    def test_the_component_content_route_keeps_the_ciphertext(self) -> None:
        token = acquire(self.db, ("tab", self.root_tab_id), self.EDITOR).token
        self.db.commit()
        resp = self.client.put(
            f"/v2/tabs/components/by-link/{self.LINK}/content",
            json={"data": {**widget_data(), "pat": "patEVIL.forged", "title": "Route"}},
            headers={**self._auth(), "X-Edit-Tokens": token},
        )
        self.assertLess(resp.status_code, 500, resp.text)
        self.assertEqual(self._stored()["pat"], self.ciphertext)
        keys.assert_no_secret(self, resp.text, keys.secrets_of(TOKEN, self.ciphertext), "content route")


class TypeChangeTests(_Fixture):
    """A canvas save that turns a non-Airtable widget into an Airtable one
    must not keep a `pat` (or any other protected field) from the old blob:
    that blob was stored as the client sent it (security review 2026-12-10,
    finding 2)."""

    OTHER_URL = "https://airtable.com/appOTHER00000000A/tblOTHER00000000B/viwOTHER00000000C"

    def setUp(self) -> None:
        super().setUp()
        self._put({"pat": TOKEN})
        self.ciphertext = self._stored()["pat"]

    def _save(self, others: dict[int, tuple[str, str, dict]]):
        """Canvas save holding the fixture's Airtable widget plus `others`
        (`component id -> (type, link, data)`)."""
        widgets = {
            str(self.component_id): {
                "type": gs.AIRTABLE_WIDGET_TYPE, "link": self.LINK, "title": self.LINK,
                "data": widget_data(),
            }
        }
        for component_id, (type_, link, data) in others.items():
            widgets[str(component_id)] = {"type": type_, "link": link, "title": link, "data": data}
        content = {
            "schemaVersion": 2,
            "layout": [
                {"id": key, "x": 0, "y": 0, "w": 3, "h": 3, "type": entry["type"]}
                for key, entry in widgets.items()
            ],
            "widgets": widgets,
        }
        return gs.update_tab_content_v2(self.db, self.root["documentId"], content)

    def _assert_nothing_planted(self, link: str) -> None:
        stored = self._stored(link)
        for key in gs.AIRTABLE_PROTECTED_DATA_FIELDS:
            self.assertNotIn(key, stored)
        self.db.expire_all()
        bundle = gs.get_airtable_component_bundle(self.db, link)
        self.assertIsNone(bundle.pat)
        self.assertFalse(bundle.data.get("hasPat"))
        # The widget the value was copied from is untouched.
        self.assertEqual(self._stored()["pat"], self.ciphertext)

    def test_a_type_change_into_airtable_drops_a_planted_token(self) -> None:
        planted_values = {
            "copied ciphertext": self.ciphertext,
            "clear token": NEW_TOKEN,
            "not a string": 12345,
        }
        index = 0
        for target_type in sorted(gs.AIRTABLE_LIKE_WIDGET_TYPES):
            for label, planted in planted_values.items():
                with self.subTest(target_type=target_type, planted=label):
                    index += 1
                    link = f"planted-{index}"
                    component_id = self._widget(link, {"items": []}, type_="text")
                    blob = {
                        "pat": planted, "sourceUrl": self.OTHER_URL,
                        "personalizeEnabled": False, "title": "mine",
                    }
                    self._save({component_id: ("text", link, blob)})
                    # Stored as sent while it is a text widget (inert there).
                    self.assertEqual(self._stored(link).get("pat"), planted)
                    self._save({component_id: (target_type, link, {"title": "mine"})})
                    self._assert_nothing_planted(link)
                    # Later saves have nothing to "preserve" either.
                    self._save({component_id: (target_type, link, {"title": "mine", "pat": planted})})
                    self._assert_nothing_planted(link)

    def test_a_blob_planted_through_the_content_write_is_dropped_too(self) -> None:
        link = "planted-content"
        component_id = self._widget(link, {"items": []}, type_="text")
        gs.update_component_content(
            self.db, link, data={"pat": self.ciphertext, "sourceUrl": self.OTHER_URL}
        )
        self.assertEqual(self._stored(link).get("pat"), self.ciphertext)
        self._save({component_id: (gs.AIRTABLE_WIDGET_TYPE, link, {})})
        self._assert_nothing_planted(link)

    def test_a_change_between_airtable_types_keeps_the_stored_token(self) -> None:
        link = "second-airtable"
        component_id = self._widget(link, widget_data(pat=self.ciphertext))
        url = self._stored(link).get("sourceUrl")
        for target_type in sorted(gs.AIRTABLE_LIKE_WIDGET_TYPES):
            with self.subTest(target_type=target_type):
                self._save({component_id: (target_type, link, {"title": "mine", "pat": "patEVIL.forged"})})
                stored = self._stored(link)
                self.assertEqual(stored["pat"], self.ciphertext)
                self.assertEqual(stored.get("sourceUrl"), url)
                self.db.expire_all()
                self.assertEqual(gs.get_airtable_component_bundle(self.db, link).pat, TOKEN)


# ══════════════════════════════════════════════════════════════════════
#   Field-ID sync
# ══════════════════════════════════════════════════════════════════════


class _FakeReader:
    def __init__(self, result=(FULL, "ok")):
        self.result = result
        self.calls: list[tuple] = []

    def __call__(self, base_id, table_id, api_key, fresh):
        self.calls.append((base_id, table_id, api_key, fresh))
        return self.result


class FieldIdSyncTests(_Fixture):
    def test_it_reads_with_the_clear_token_and_writes_the_ciphertext_back(self) -> None:
        ciphertext = keys.encrypt_for_test(TOKEN)
        self._set_stored(widget_data(pat=ciphertext, personalizeColumn="Email"))
        reader = _FakeReader()
        with mock.patch.dict(os.environ, CONVERSION_ON):
            result = sync_field_ids(self.db, self.LINK, trigger=SyncTrigger.JOB, read_field_list=reader)
        self.assertEqual(result.outcome, CONVERTED)
        self.assertEqual(reader.calls, [("appFAKE00000000AA", "tblFAKE00000000BB", TOKEN, True)])
        stored = self._stored()
        self.assertEqual(stored["pat"], ciphertext)
        self.assertEqual(stored["selectedColumns"], [NAME, STATUS])
        self.assertEqual(stored[FIELD_NAMES_KEY], RECORD)

    def test_an_unreadable_token_is_no_token(self) -> None:
        self._set_stored(widget_data(pat=keys.encrypt_for_test(TOKEN, keys.OTHER_KEY)))
        before = self._stored()
        reader = _FakeReader()
        with self.assertLogs(SECRET_BOX_LOGGER, level="ERROR"):
            result = sync_field_ids(self.db, self.LINK, trigger=SyncTrigger.JOB, read_field_list=reader)
        self.assertEqual(result.outcome, FAILED)
        self.assertEqual(reader.calls, [])
        self.assertEqual(self._stored(), before)


class FieldIdSyncNoKeyTests(keys.NoKeyMixin, _Fixture):
    def test_a_clear_token_reads_as_today(self) -> None:
        self._set_stored(widget_data(pat=f" {TOKEN} "))
        reader = _FakeReader()
        with mock.patch.dict(os.environ, CONVERSION_ON):
            sync_field_ids(self.db, self.LINK, trigger=SyncTrigger.JOB, read_field_list=reader)
        self.assertEqual(reader.calls[0][2], TOKEN)
        self.assertEqual(self._stored()["pat"], f" {TOKEN} ")


# ══════════════════════════════════════════════════════════════════════
#   AirtableService tripwire (§4.4, owner 2026-12-08)
# ══════════════════════════════════════════════════════════════════════


def _token_methods() -> list[str]:
    """Every public AirtableService method that takes `api_key`."""
    out = []
    for name, member in inspect.getmembers(AirtableService, predicate=inspect.isfunction):
        if name.startswith("_"):
            continue
        if "api_key" in inspect.signature(member).parameters:
            out.append(name)
    return sorted(out)


class TripwireTests(unittest.TestCase):
    ENC = "enc:v1:0011aabb:gAAAAABfakefernettoken"

    def setUp(self) -> None:
        settings = mock.MagicMock()
        with mock.patch.object(airtable_service_module, "Api"):
            self.service = AirtableService(settings)

    def _assert_trips(self, call) -> None:
        with self.assertRaises(EncryptedTokenError) as caught:
            result = call()
            if inspect.isawaitable(result):
                asyncio.run(result)
        self.assertNotIn(self.ENC, str(caught.exception))
        self.assertNotIn("0011aabb", str(caught.exception))

    def test_the_public_entry_points_are_the_ones_known(self) -> None:
        # A new method taking a token must be added here AND guarded.
        self.assertEqual(_token_methods(), sorted([
            "check_schema_permission",
            "fetch_table_field_hints",
            "fetch_table_field_hints_with_status",
            "fetch_widget_chart_cached",
            "fetch_widget_drilldown_cached",
            "fetch_widget_full_rows_cached",
            "fetch_widget_index_rows",
            "fetch_widget_metric_cached",
            "fetch_widget_rows",
            "fetch_widget_rows_cached",
            "field_list_held",
            "field_list_needs_refresh",
            "get_field_list",
            "preview_from_url",
            "preview_schema",
            "preview_widget_chart",
            "preview_widget_config",
            "read_field_list_for_sync",
            "refresh_field_list",
            "refresh_field_list_unless_failed",
            "warm_widget_cache",
        ]))

    def test_every_public_entry_point_refuses_ciphertext(self) -> None:
        for name in _token_methods():
            for value in (self.ENC, f"  {self.ENC}"):
                with self.subTest(method=name, padded=value != self.ENC):
                    method = getattr(self.service, name)
                    self._assert_trips(lambda: method(api_key=value))

    def test_positional_api_key_too(self) -> None:
        self._assert_trips(lambda: self.service.preview_from_url(URL, None, None, self.ENC))

    def test_the_fingerprint_and_the_api_builder_refuse_it(self) -> None:
        self._assert_trips(lambda: AirtableService._token_fingerprint(self.ENC))
        with mock.patch.object(airtable_service_module, "Api") as api:
            self._assert_trips(lambda: airtable_service_module._widget_api(self.ENC))
            api.assert_not_called()

    def test_every_widget_api_build_goes_through_the_check(self) -> None:
        # Only `__init__` (the env key, settings.AIRTABLE_API_KEY) and
        # `_widget_api` construct `Api` directly.
        source = inspect.getsource(airtable_service_module)
        builders = [line.strip() for line in source.splitlines() if " Api(" in line and not line.strip().startswith("#")]
        self.assertEqual(
            sorted(builders),
            sorted(["self._api = Api(settings.AIRTABLE_API_KEY)", "return Api(token, **kwargs)"]),
        )

    def test_clear_tokens_pass(self) -> None:
        with mock.patch.object(airtable_service_module, "Api") as api:
            airtable_service_module._widget_api(f" {TOKEN} ", retry_strategy=None)
        api.assert_called_once_with(TOKEN, retry_strategy=None)
        self.assertIsNotNone(AirtableService._token_fingerprint(TOKEN))
        self.assertIsNone(AirtableService._token_fingerprint(""))


# ══════════════════════════════════════════════════════════════════════
#   Scripts (§4.6). Never run against a database here: the fixture's SQLite.
# ══════════════════════════════════════════════════════════════════════


class ScriptTests(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.ciphertext = keys.encrypt_for_test(TOKEN)
        self.other = keys.encrypt_for_test(NEW_TOKEN, keys.OTHER_KEY)
        self._set_stored(widget_data(pat=self.ciphertext))
        self._widget("pat-metric", widget_data(pat="patCLEAR0003.clearsecret0123456789"), type_=gs.AIRTABLE_METRIC_WIDGET_TYPE)
        self._widget("pat-chart", widget_data(pat=self.other), type_=gs.AIRTABLE_CHART_WIDGET_TYPE)
        self._widget("pat-none", widget_data())

    def test_list_tokens_shows_hints_encryption_and_every_type(self) -> None:
        import contextlib
        import io

        from scripts import list_airtable_widget_tokens as script

        out = io.StringIO()
        with mock.patch.object(script, "get_settings", wraps=script.get_settings) as settings, \
                contextlib.redirect_stdout(out), \
                mock.patch.object(secret_box, "read_secret", side_effect=AssertionError("logs per row")):
            self.assertEqual(script.main(self.db), 0)
        self.assertEqual(settings.call_count, 1, "settings resolved once per run")
        text = out.getvalue()
        lines = {
            line.split()[0]: line
            for line in text.splitlines()
            if len(line.split()) > 1 and line.split()[0].isdigit() and line.split()[1] in gs.AIRTABLE_LIKE_WIDGET_TYPES
        }
        self.assertEqual(len(lines), 4)
        table = lines[str(self.component_id)]
        self.assertIn(HINT, table)
        self.assertIn(" yes ", table)  # pat stored, encrypted
        metric = next(line for line in lines.values() if "pat-metric" in line)
        self.assertIn("airtable_metric", metric)
        self.assertIn("patCLEAR0003", metric)
        chart = next(line for line in lines.values() if "pat-chart" in line)
        self.assertIn(f"unreadable (key {secret_box.key_id(keys.OTHER_KEY)})", chart)
        none = next(line for line in lines.values() if "pat-none" in line)
        self.assertIn(" NO ", none)
        self.assertIn("4 Airtable widget(s); 3 with a token stored, 2 of them encrypted, 1 unreadable here.", text)
        keys.assert_no_secret(
            self, text,
            keys.secrets_of(TOKEN, NEW_TOKEN, "patCLEAR0003.clearsecret0123456789", self.ciphertext, self.other),
            "script output",
        )

    def test_list_tokens_columns_without_a_key(self) -> None:
        from scripts import list_airtable_widget_tokens as script

        self.assertEqual(script.token_columns(TOKEN, [], True), ("yes", "no", HINT))
        self.assertEqual(script.token_columns(TOKEN, [], False), ("yes", "no", "unreadable"))
        kid = secret_box.key_id(keys.TEST_KEY)
        self.assertEqual(script.token_columns(self.ciphertext, [], True), ("yes", "yes", f"unreadable (key {kid})"))
        self.assertEqual(script.token_columns(self.ciphertext, [keys.TEST_KEY], False), ("yes", "yes", HINT))
        self.assertEqual(script.token_columns(None, [], True), ("NO", "no", "-"))

    def test_field_id_scripts_load_the_decrypted_token_once_per_run(self) -> None:
        from scripts import airtable_field_ids_common as common

        with mock.patch.object(common, "get_settings", wraps=common.get_settings) as settings, \
                mock.patch.object(secret_box, "read_secret", side_effect=AssertionError("logs per row")):
            widgets = {w.link: w for w in common.load_widgets(self.db)}
        self.assertEqual(settings.call_count, 1)
        self.assertEqual(widgets[self.LINK].token, TOKEN)
        self.assertFalse(widgets[self.LINK].token_unreadable)
        self.assertEqual(widgets[self.LINK].content["pat"], self.ciphertext, "content keeps the stored value")
        self.assertEqual(widgets["pat-metric"].token, "patCLEAR0003.clearsecret0123456789")
        self.assertEqual((widgets["pat-chart"].token, widgets["pat-chart"].token_unreadable), ("", True))
        self.assertEqual((widgets["pat-none"].token, widgets["pat-none"].token_unreadable), ("", False))

    def test_to_names_compares_stored_with_stored(self) -> None:
        from scripts import airtable_field_ids_common as common
        from scripts import airtable_field_ids_to_names as script

        self._set_stored(widget_data(pat=self.ciphertext, selectedColumns=[NAME], **{FIELD_NAMES_KEY: RECORD}))
        widget = next(w for w in common.load_widgets(self.db) if w.link == self.LINK)
        names = script._Names(mapping={NAME: ["Name"]}, live=None)
        # Unchanged row: written, the token bytes put back as they were.
        outcome, _lines = script._write(self.db, widget, names)
        self.assertEqual(outcome, script.REVERTED)
        self.assertEqual(self._stored()["selectedColumns"], ["Name"])
        self.assertEqual(self._stored()["pat"], self.ciphertext)
        # The token changed in between (other bytes): not written.
        self._set_stored(widget_data(pat=keys.encrypt_for_test(NEW_TOKEN), selectedColumns=[NAME], **{FIELD_NAMES_KEY: RECORD}))
        outcome, lines = script._write(self.db, widget, names)
        self.assertEqual(outcome, script.LOCKED)
        self.assertIn("token changed", " ".join(lines))
        self.assertEqual(self._stored()["selectedColumns"], [NAME])


# ══════════════════════════════════════════════════════════════════════
#   Leaks
# ══════════════════════════════════════════════════════════════════════


class LeakTests(_Fixture):
    def test_no_response_log_or_exception_carries_a_secret(self) -> None:
        records: list[logging.LogRecord] = []

        class _Keep(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = _Keep(level=logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(handler)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, old_level)

        texts: dict[str, str] = {}
        texts["put new"] = self._put({"pat": TOKEN}).text
        ciphertext = self._stored()["pat"]
        texts["put same"] = self._put({"pat": TOKEN}).text
        texts["get config"] = self._get_config().text
        enc_in = keys.encrypt_for_test(NEW_TOKEN)
        texts["put enc"] = self._put({"pat": enc_in}).text
        bundle = gs.get_airtable_component_bundle(self.db, self.LINK)
        texts["bundle config"] = json.dumps(bundle.config, default=str)
        texts["bundle data"] = json.dumps(bundle.data, default=str)
        # An unreadable value, read through every view.
        unreadable = keys.encrypt_for_test(NEW_TOKEN, keys.OTHER_KEY)
        self._set_stored(widget_data(pat=unreadable))
        texts["get unreadable"] = self._get_config().text
        texts["rows unreadable"] = self.client.get(
            f"/data/airtable/component/{self.LINK}/rows", headers=self._auth()
        ).text
        try:
            AirtableService._token_fingerprint(ciphertext)
        except EncryptedTokenError as exc:
            texts["tripwire"] = f"{exc!r} {exc}"
        texts["logs"] = "\n".join(
            f"{r.getMessage()} {r.exc_text or ''}" for r in records
        )

        secrets = keys.secrets_of(TOKEN, NEW_TOKEN, ciphertext, enc_in, unreadable)
        for where, text in texts.items():
            with self.subTest(where=where):
                keys.assert_no_secret(self, text, secrets, where)
        self.assertIn("tripwire", texts, "the tripwire did not fire on the ciphertext")


if __name__ == "__main__":
    unittest.main()
