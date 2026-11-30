"""Regressions for the 2026-11-30 pre-push review of the MCP feature (Hub side).

Each test fails on the code before the fix it names.
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import tests.test_mcp_oauth_hardening as hardening_tests
from app.db_v2.database import BaseV2
from app.db_v2.models.mcp_oauth import McpOAuthRefreshTokenV2
from app.models.auth import UserInfo
from app.routers import bot_management
from app.services import bot_settings_edit_lock as edit_lock
from tests.test_bot_management_mcp import ADMIN, _app_settings, _Base
from tests.test_bot_settings_edit_lock import FakeStore
from tests.test_mcp_oauth_rate_limit import mcp_settings

OTHER = UserInfo(email="other.admin@renphil.org", name="Other Admin", roles=["Hub Admin"])
HAIKU = "anthropic_claude_haiku_45"


# -- ACL #1: the edit lock never blocks switching access off --------------


class EditLockNeverBlocksNarrowingTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.store = FakeStore()
        for target in (patch.object(edit_lock, "_store", return_value=self.store),
                       patch("app.config.get_settings", return_value=_app_settings()),
                       patch.dict(os.environ, {"AGENT_API_URL": "https://agent.internal.example"})):
            target.start()
            self.addCleanup(target.stop)
        bot_management.acquire_settings_lock(current_user=ADMIN)

    def _save(self, user, **fields):
        fields.setdefault("expected_version_id", bot_management._active_version(self.db).id)
        request = bot_management.UpdateBotSettingsRequest(active_model_key=HAIKU, **fields)
        http_request = SimpleNamespace(headers={"Authorization": "Bearer admin-session"})
        return bot_management.update_settings(request, http_request, current_user=user, db=self.db)

    def test_another_admin_can_switch_access_off_while_the_form_is_locked(self):
        saved = self._save(OTHER, bot_enabled=False, mcp_external_tools_disabled=["drive_search"])["active"]["settings"]
        self.assertFalse(saved["bot_enabled"])
        self.assertIn("drive_search", saved["mcp_external_tools_disabled"])
        # The editor keeps the lock: it was not theirs to release.
        self.assertEqual(edit_lock.current().email, ADMIN.email)

    def test_a_save_that_also_edits_something_else_is_still_refused(self):
        with self.assertRaises(HTTPException) as caught:
            self._save(OTHER, bot_enabled=False, answer_cache_enabled=False)
        self.assertEqual(caught.exception.status_code, 423)

    def test_a_save_that_changes_nothing_is_still_refused(self):
        with self.assertRaises(HTTPException) as caught:
            self._save(OTHER)
        self.assertEqual(caught.exception.status_code, 423)

    def test_narrowing_rules(self):
        narrows = bot_management._narrows_access_only
        self.assertTrue(narrows({"mcp_claude_enabled": True}, {"mcp_claude_enabled": False}))
        self.assertTrue(narrows({"mcp_external_tools_disabled": ["a"]}, {"mcp_external_tools_disabled": ["a", "b"]}))
        self.assertFalse(narrows({"mcp_external_tools_disabled": ["a"]}, {"mcp_external_tools_disabled": ["b"]}))
        self.assertFalse(narrows({"mcp_claude_enabled": False}, {"mcp_claude_enabled": True}))
        self.assertFalse(narrows({"hub_ai_tool_mode": "mcp"}, {"hub_ai_tool_mode": "local"}))
        self.assertFalse(narrows({}, {}))


class EditLockKeyScopeTests(unittest.TestCase):
    def test_the_key_names_the_configuration_database_never_its_credentials(self):
        with patch.dict(os.environ, {"DATABASE_URL_V2": "postgresql://u:secret@dev-host:5432/hub"}):
            dev = edit_lock.lock_key()
        with patch.dict(os.environ, {"DATABASE_URL_V2": "postgresql://u:secret@prod-host:5432/hub"}):
            prod = edit_lock.lock_key()
        with patch.dict(os.environ, {"DATABASE_URL_V2": "postgresql://u:other@dev-host:5432/hub"}):
            dev_again = edit_lock.lock_key()
        self.assertNotEqual(dev, prod)
        self.assertEqual(dev, dev_again)  # a rotated password keeps the same lock
        self.assertTrue(dev.startswith(edit_lock.LOCK_KEY_PREFIX + ":"))
        self.assertNotIn("secret", dev)
        self.assertNotIn("dev-host", dev)


# -- ACL #2: the Agent probe runs before the configuration row lock -------


class ProbeBeforeRowLockTests(_Base):
    def test_switching_to_mcp_probes_before_locking_the_row(self):
        order: list[str] = []
        real_lock = bot_management._lock_configuration_state

        def lock(db):
            order.append("lock")
            return real_lock(db)

        def probe():
            order.append("probe")
            return {"configured": True}

        with patch("app.config.get_settings", return_value=_app_settings()), \
                patch.object(edit_lock, "_store", return_value=None), \
                patch.object(bot_management, "_lock_configuration_state", side_effect=lock), \
                patch.object(bot_management, "_mcp_runtime_probe", side_effect=probe):
            request = bot_management.UpdateBotSettingsRequest(
                active_model_key=HAIKU, hub_ai_tool_mode="mcp",
                expected_version_id=bot_management._active_version(self.db).id,
            )
            bot_management.update_settings(request, SimpleNamespace(headers={}), current_user=ADMIN, db=self.db)
        self.assertEqual(order[0], "probe")
        self.assertIn("lock", order)


# -- ACL #3: switching a provider off revokes every client mapped to it ---


class SwitchOffRevokesEveryMappedClientTests(unittest.TestCase):
    def test_a_mapped_but_not_admissible_client_is_revoked_too(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        BaseV2.metadata.create_all(engine, tables=[McpOAuthRefreshTokenV2.__table__])
        db = sessionmaker(bind=engine)()
        now = datetime.now(timezone.utc)
        for index, client_id in enumerate((hardening_tests.CLAUDE_CLIENT, "claude-legacy-client")):
            db.add(McpOAuthRefreshTokenV2(
                family_id=f"{index}" * 32, token_hash=f"{index}" * 64, client_id=client_id, user_email="x@renphil.org",
                user_subject="7", scope="renphil.mcp.read", created_at=now, expires_at=now + timedelta(days=1),
                family_expires_at=now + timedelta(days=2),
            ))
        db.commit()
        base = mcp_settings(MCP_OAUTH_REFRESH_TOKENS_ENABLED=True)
        providers = json.loads(base.MCP_OAUTH_CLIENT_PROVIDERS_JSON)
        providers["claude-legacy-client"] = "claude"  # mapped, but not an admissible client
        settings = mcp_settings(MCP_OAUTH_REFRESH_TOKENS_ENABLED=True, MCP_OAUTH_CLIENT_PROVIDERS_JSON=json.dumps(providers))
        with patch.object(bot_management, "get_app_settings", lambda: settings):
            bot_management._revoke_mcp_refresh_families(db, {**hardening_tests.ENABLED_EXTERNAL, "mcp_claude_enabled": False})
        db.expire_all()
        self.assertTrue(all(row.revoked_at is not None for row in db.query(McpOAuthRefreshTokenV2)))
        db.close()


# -- ACL #4: refused calls do not count towards the anomaly limit ---------


class AnomalyCountsOnlyAdmittedCallsTests(unittest.TestCase):
    setUp = hardening_tests.LiveSessionTests.setUp
    _settings = staticmethod(hardening_tests.LiveSessionTests._settings)
    _family = hardening_tests.LiveSessionTests._family
    http = hardening_tests.LiveSessionTests.http
    call = hardening_tests.LiveSessionTests.call

    def test_calls_refused_by_the_session_check_are_not_counted(self):
        self.settings = self._settings(MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON=json.dumps({"claude": 2}))
        revoked = self._family(revoked_at=datetime.now(timezone.utc))
        for _ in range(3):
            self.assertEqual(self.call(sid=revoked).status_code, 403)
        live = self._family()
        self.assertEqual([self.call(sid=live).status_code for _ in range(2)], [200, 200])


# -- ACL #5: the shared viewer still gates every link; payload = viewable --


class _FakeQuery:
    def __init__(self, component_id=None):
        self.component_id = component_id

    def filter(self, criterion):
        return _FakeQuery(criterion.right.value)

    def first(self):
        return SimpleNamespace(id=self.component_id)


class _FakeDb:
    def query(self, _model):
        return _FakeQuery()


class SharedViewerStillGatesEachLinkTests(unittest.TestCase):
    def check(self, *, is_admin: bool):
        import app.routers.airtable as airtable

        bundles = {"link-a": SimpleNamespace(component_id=1), "link-b": SimpleNamespace(component_id=2)}
        granted_calls: list[int] = []

        def granted(_db, user_id, node, *, is_admin, closures):
            granted_calls.append(node[1])
            self.assertEqual((user_id, is_admin), (7, False))
            return node == ("component", 1)

        viewer = (SimpleNamespace(id=7), object(), is_admin)
        with patch.object(airtable, "granted_single_node", side_effect=granted):
            results = {
                link: airtable._airtable_component_visible_to(_FakeDb(), link, "m@renphil.org", viewer=viewer, bundle=bundle)
                for link, bundle in bundles.items()
            }
        return results, granted_calls

    def test_a_member_sees_only_the_granted_component(self):
        results, calls = self.check(is_admin=False)
        self.assertEqual(results["link-a"].id, 1)
        self.assertIsNone(results["link-b"])
        self.assertEqual(sorted(calls), [1, 2])  # each link checked on its own

    def test_an_admin_bypasses_the_grant_check(self):
        results, calls = self.check(is_admin=True)
        self.assertEqual((results["link-a"].id, results["link-b"].id), (1, 2))
        self.assertEqual(calls, [])


class PayloadGrantedOnRealVisibilityTests(unittest.TestCase):
    def test_revealed_ancestors_are_not_granted_the_granted_component_is(self):
        from app.routers.agent_access import _is_payload_granted
        from app.services.access_visibility_service import NodeTree, VisibilityResult, list_visible_nodes

        hub, tab, component = ("hub", 1), ("tab", 10), ("component", 100)
        tree = NodeTree(parents={hub: None, tab: hub, component: tab}, root=hub, mirror_targets={})
        visibility = VisibilityResult(
            tree=tree, granted_view={component}, granted_edit=set(), visible={hub, tab, component},
        )
        keys = {f"{n['node_kind']}:{n['node_id']}" for n in list_visible_nodes(visibility) if _is_payload_granted(n)}
        self.assertEqual(keys, {"component:100"})


if __name__ == "__main__":
    unittest.main()
