"""RenPhil Knowledge documents and triggers for flow blueprints and Task Flows."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from tests.test_task_flows import (  # noqa: F401 - shared fixture and env defaults
    APPLY,
    EDITOR,
    NO_EDIT,
    VIEWER,
    _Access,
    _DbTestCase,
)

from fastapi.testclient import TestClient  # noqa: E402

from app.db_v2.database import get_db_v2  # noqa: E402
from app.db_v2.models.category import CategoryV2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.main import app  # noqa: E402
from app.routers import agent_access  # noqa: E402
from app.services import agent_identity  # noqa: E402
from app.services import flow_blueprint_service as bps  # noqa: E402
from app.services import flow_category_service as cats  # noqa: E402
from app.services import task_flow_knowledge_documents as docs  # noqa: E402
from app.services import task_flow_knowledge_sync as sync  # noqa: E402
from app.services import task_flow_service as svc  # noqa: E402

SECRET = "test-sync-secret"
ADMIN = _Access(edit=True, admin=True)  # ViewerAccess.full_access: view and edit everywhere


class _Recorder:
    """Captures what each commit would send to the Agent."""

    def __init__(self) -> None:
        self.batches: list[list[dict]] = []

    def __call__(self, marked: list[dict]) -> None:
        self.batches.append(marked)

    def take(self) -> dict[str, tuple[str, str]]:
        """``document_id -> (operation, trigger)`` over every batch so far, then reset."""
        seen = {m["document_id"]: (m["operation"], m["trigger"]) for batch in self.batches for m in batch}
        self.batches = []
        return seen


class _KnowledgeCase(_DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sent = _Recorder()
        previous = sync.set_dispatcher(self.sent)
        self.addCleanup(sync.set_dispatcher, previous)

    def _diamond(self, title="Onboarding"):
        """A -> (B, C) -> D: B and C need A, D needs B and C."""
        return self._blueprint(
            [
                {"key": "a", "title": "Collect documents", "description": "Passport and contract"},
                {"key": "b", "title": "Create accounts", "prerequisite_keys": ["a"]},
                {"key": "c", "title": "Order laptop", "prerequisite_keys": ["a"]},
                {"key": "d", "title": "First day", "prerequisite_keys": ["b", "c"]},
            ],
            title=title,
        )


class BlueprintDocumentTests(_KnowledgeCase):
    def test_blueprint_document_follows_the_schema(self):
        bp_id, ids = self._diamond()
        doc = docs.build_blueprint_documents(self.db, [bp_id], trigger="created")[bp_id]

        self.assertEqual(
            {k: doc[k] for k in ("schema_version", "document_type", "document_id", "operation", "trigger")},
            {"schema_version": 1, "document_type": "flow_blueprint", "document_id": f"flow_blueprint:{bp_id}",
             "operation": "upsert", "trigger": "created"},
        )
        self.assertEqual(doc["access"], {"visibility": "all_signed_in_users"})
        self.assertEqual(doc["blueprint"]["version"],
                         {"number": 1, "root_blueprint_id": bp_id, "based_on_blueprint_id": None})
        self.assertEqual(doc["blueprint"]["owner"]["email"], "owner@renphil.org")
        self.assertEqual(set(doc["blueprint"]["notification_settings"]), {"flow_owners", "assignees"})
        # Depth order, then id: A(0), B(1), C(1), D(2).
        self.assertEqual([t["title"] for t in doc["tasks"]],
                         ["Collect documents", "Create accounts", "Order laptop", "First day"])
        self.assertEqual([t["depth"] for t in doc["tasks"]], [0, 1, 1, 2])
        first_day = doc["tasks"][3]
        self.assertEqual({p["title"] for p in first_day["prerequisites"]}, {"Create accounts", "Order laptop"})
        self.assertEqual(doc["tasks"][0]["dependents"],
                         [{"id": ids["Create accounts"], "title": "Create accounts"},
                          {"id": ids["Order laptop"], "title": "Order laptop"}])
        self.assertEqual(doc["graph"], {"task_count": 4, "prerequisite_count": 4,
                                        "start_task_ids": [ids["Collect documents"]],
                                        "end_task_ids": [ids["First day"]]})
        text = doc["search_text"]
        self.assertIn("Flow blueprint: Onboarding", text)
        self.assertIn("Passport and contract", text)
        self.assertLess(text.index("Collect documents"), text.index("First day"))
        self.assertIsInstance(doc["occurred_at"], str)  # JSON-ready

    def test_fingerprint_ignores_event_fields_and_tracks_content(self):
        bp_id, _ = self._diamond()
        one = docs.build_blueprint_documents(self.db, [bp_id], trigger="created")[bp_id]
        two = docs.build_blueprint_documents(self.db, [bp_id], trigger="updated")[bp_id]
        self.assertEqual(one["content_fingerprint"], two["content_fingerprint"])
        bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False,
                             changes={"description": "New"}, apply_to_existing_flows=True)
        three = docs.build_blueprint_documents(self.db, [bp_id])[bp_id]
        self.assertNotEqual(one["content_fingerprint"], three["content_fingerprint"])
        self.assertEqual(docs.fingerprint(three), three["content_fingerprint"])

    def test_parse_document_id_is_strict(self):
        self.assertEqual(docs.parse_document_id("task_flow:12"), ("task_flow", 12))
        self.assertEqual(docs.parse_document_id("flow_blueprint:3"), ("flow_blueprint", 3))
        for bad in ("task_flow:0", "task_flow:-1", "task_flow:01", "task_flow:1.5", "tab:3", "task_flow", "",
                    "task_flow:١٢", "flow_blueprint:3 "):
            self.assertIsNone(docs.parse_document_id(bad), bad)


class FlowDocumentTests(_KnowledgeCase):
    def test_flow_document_reports_status_waiting_and_next_tasks(self):
        bp_id, ids = self._diamond()
        flow = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id, self.bob.id])[0]
        tasks = {t["title"]: t["id"] for t in flow["tasks"]}
        self._set_status(tasks["Collect documents"], "Completed")
        self._set_status(tasks["Create accounts"], "In Progress")

        doc = docs.build_flow_documents(self.db, [flow["id"]], trigger="task_status_changed")[flow["id"]]
        self.assertEqual(doc["document_id"], f"task_flow:{flow['id']}")
        self.assertEqual(doc["access"], {"component_id": self.component.id, "owner_user_id": self.owner.id,
                                         "assignee_user_ids": [self.alice.id, self.bob.id],
                                         "rule": "editors_see_all_else_owner_or_assignee"})
        self.assertEqual(doc["flow"]["status"], "In Progress")
        self.assertEqual(doc["flow"]["mode"], "group")
        self.assertEqual(doc["flow"]["blueprint"], {"id": bp_id, "title": "Onboarding", "version": 1,
                                                    "root_blueprint_id": bp_id})
        self.assertEqual(doc["flow"]["progress"], {"total": 4, "completed": 1, "skipped": 0, "in_progress": 1,
                                                   "pending": 2, "blocked": 0, "done_ratio": 0.25})
        by_title = {t["title"]: t for t in doc["tasks"]}
        self.assertEqual(by_title["First day"]["waiting_on"],
                         [{"id": tasks["Create accounts"], "title": "Create accounts", "status": "In Progress"},
                          {"id": tasks["Order laptop"], "title": "Order laptop", "status": "Pending"}])
        self.assertFalse(by_title["First day"]["is_enabled"])
        self.assertEqual(by_title["Create accounts"]["prerequisites"],
                         [{"id": tasks["Collect documents"], "title": "Collect documents", "status": "Completed"}])
        self.assertEqual(by_title["Create accounts"]["waiting_on"], [])
        self.assertEqual(doc["next_task_ids"], [tasks["Create accounts"], tasks["Order laptop"]])
        text = doc["search_text"]
        self.assertIn("Flow status: In Progress", text)
        self.assertIn("Waiting on: Create accounts (In Progress), Order laptop (Pending)", text)
        self.assertIn("alice@renphil.org", text)

    def test_hold_removes_next_tasks(self):
        bp_id, _ = self._diamond()
        flow = self._flow(bp_id)[0]
        svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT,
                        changes={"is_on_hold": True})
        doc = docs.build_flow_documents(self.db, [flow["id"]])[flow["id"]]
        self.assertTrue(doc["flow"]["is_on_hold"])
        self.assertTrue(all(t["is_on_hold"] for t in doc["tasks"]))
        self.assertEqual(doc["next_task_ids"], [])

    def test_missing_objects_build_nothing(self):
        self.assertEqual(docs.build_flow_documents(self.db, [999]), {})
        self.assertIsNone(docs.build_document(self.db, "task_flow:999"))
        self.assertIsNone(docs.build_document(self.db, "flow_blueprint:999"))
        self.assertIsNone(docs.build_document(self.db, "tab:1"))

    def test_manifest_lists_every_document_with_its_fingerprint(self):
        bp_id, _ = self._diamond()
        flow = self._flow(bp_id)[0]
        entries = {e["document_id"]: e["content_fingerprint"] for e in docs.manifest(self.db)}
        self.assertEqual(set(entries), {f"flow_blueprint:{bp_id}", f"task_flow:{flow['id']}"})
        self.assertEqual(entries[f"task_flow:{flow['id']}"],
                         docs.build_document(self.db, f"task_flow:{flow['id']}")["content_fingerprint"])


class TriggerTests(_KnowledgeCase):
    def test_flow_lifecycle_triggers(self):
        bp_id, _ = self._diamond()
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{bp_id}": ("upsert", "created")})

        flow = self._flow(bp_id)[0]
        doc_id = f"task_flow:{flow['id']}"
        self.assertEqual(self.sent.take(), {doc_id: ("upsert", "created")})

        first = flow["tasks"][0]["id"]
        self._set_status(first, "In Progress")
        self.assertEqual(self.sent.take(), {doc_id: ("upsert", "task_status_changed")})

        # An assignee changing the status (as the coming webhook will) triggers too.
        self._set_status(first, "Completed", caller=self.alice)
        self.assertEqual(self.sent.take(), {doc_id: ("upsert", "task_status_changed")})

        svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT,
                        changes={"is_on_hold": True})
        self.assertEqual(self.sent.take(), {doc_id: ("upsert", "hold_changed")})

        svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT,
                        changes={"assignees": [self.bob.id]})
        self.assertEqual(self.sent.take(), {doc_id: ("upsert", "assignees_changed")})

        svc.delete_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT)
        self.assertEqual(self.sent.take(), {doc_id: ("delete", "deleted")})

    def test_one_per_person_split_creates_documents_for_new_flows(self):
        bp_id, _ = self._diamond()
        flow = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id, self.bob.id])[0]
        self.sent.take()
        flows = svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False,
                                can_edit_component=NO_EDIT, changes={"mode": "1-per-person"})
        self.assertEqual(self.sent.take(), {f"task_flow:{flow['id']}": ("upsert", "mode_changed"),
                                            f"task_flow:{flows[1]['id']}": ("upsert", "created")})

    def test_refused_and_failed_writes_send_nothing(self):
        bp_id, _ = self._diamond()
        flow = self._flow(bp_id)[0]
        self.sent.take()
        second = flow["tasks"][1]["id"]
        with self.assertRaises(svc.TaskFlowError):  # disabled until its prerequisite is done
            self._set_status(second, "Completed")
        with self.assertRaises(svc.TaskFlowError):  # Bob is neither owner nor assignee
            self._set_status(flow["tasks"][0]["id"], "Completed", caller=self.bob)
        with self.assertRaises(svc.TaskFlowError):
            svc.delete_flow(self.db, flow["id"], caller_id=self.bob.id, is_admin=False, can_edit_component=NO_EDIT)
        self.assertEqual(self.sent.take(), {})

        # A failure after the marks were made: the rollback drops them.
        with patch.object(svc, "recompute_flow_status", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self._set_status(flow["tasks"][0]["id"], "In Progress")
        self.assertEqual(sync.pending_document_ids(self.db), {})
        self.assertEqual(self.sent.take(), {})

    def test_blueprint_edit_applied_to_flows_reindexes_them(self):
        bp_id, ids = self._diamond()
        flow = self._flow(bp_id)[0]
        self.sent.take()
        bps.update_blueprint_task(self.db, ids["Order laptop"], caller_id=self.owner.id, is_admin=False,
                                  changes={"title": "Order laptop and phone"}, apply_to_existing_flows=True)
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{bp_id}": ("upsert", "task_updated"),
                                            f"task_flow:{flow['id']}": ("upsert", "blueprint_change_applied")})
        bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                  fields={"title": "Badge"}, prerequisite_task_ids=[ids["First day"]],
                                  dependent_task_ids=[], apply_to_existing_flows=True)
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{bp_id}": ("upsert", "task_added"),
                                            f"task_flow:{flow['id']}": ("upsert", "blueprint_change_applied")})
        bps.delete_blueprint_task(self.db, ids["Order laptop"], caller_id=self.owner.id, is_admin=False,
                                  apply_to_existing_flows=True)
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{bp_id}": ("upsert", "task_removed"),
                                            f"task_flow:{flow['id']}": ("upsert", "blueprint_change_applied")})
        bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False,
                             changes={"title": "Onboarding 2027"}, apply_to_existing_flows=True)
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{bp_id}": ("upsert", "updated"),
                                            f"task_flow:{flow['id']}": ("upsert", "blueprint_change_applied")})
        bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False,
                             changes={"notify_flow_owners_on_hold": False}, apply_to_existing_flows=True)
        self.assertEqual(self.sent.take()[f"flow_blueprint:{bp_id}"], ("upsert", "settings_changed"))

    def test_edit_kept_off_existing_flows_creates_a_version_document_only(self):
        bp_id, ids = self._diamond()
        flow = self._flow(bp_id)[0]
        self.sent.take()
        result = bps.update_blueprint_task(self.db, ids["Order laptop"], caller_id=self.owner.id, is_admin=False,
                                           changes={"title": "Order phone"}, apply_to_existing_flows=False)
        self.assertTrue(result["created_version"])
        version_id = result["task"]["flow_blueprint_id"]
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{version_id}": ("upsert", "version_created")})
        version = docs.build_document(self.db, f"flow_blueprint:{version_id}")
        self.assertEqual(version["blueprint"]["version"],
                         {"number": 2, "root_blueprint_id": bp_id, "based_on_blueprint_id": bp_id})
        # The existing flow keeps the first version's task title.
        flow_doc = docs.build_document(self.db, f"task_flow:{flow['id']}")
        self.assertIn("Order laptop", [t["title"] for t in flow_doc["tasks"]])

    def test_deleting_a_blueprint_deletes_its_flows_and_relinks_versions(self):
        bp_id, ids = self._diamond()
        flow = self._flow(bp_id)[0]
        version_id = bps.update_blueprint_task(
            self.db, ids["Order laptop"], caller_id=self.owner.id, is_admin=False,
            changes={"title": "Order phone"}, apply_to_existing_flows=False,
        )["task"]["flow_blueprint_id"]
        self.sent.take()
        bps.delete_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False)
        sent = self.sent.take()
        self.assertEqual(sent[f"flow_blueprint:{bp_id}"], ("delete", "deleted"))
        self.assertEqual(sent[f"task_flow:{flow['id']}"], ("delete", "blueprint_deleted"))
        self.assertEqual(sent[f"flow_blueprint:{version_id}"], ("upsert", "updated"))
        self.assertEqual(docs.build_document(self.db, f"flow_blueprint:{version_id}")["blueprint"]["version"]
                         ["root_blueprint_id"], version_id)

    def test_category_deletion_reindexes_blueprints_and_flows(self):
        category = CategoryV2(name="HR", created_by=self.owner.id)
        self.db.add(category)
        self.db.commit()
        bp_id, _ = self._diamond()
        bps.assign_blueprint_categories(self.db, bp_id, [category.id], caller_id=self.owner.id, is_admin=False,
                                        apply_to_existing_flows=True)
        flow = self._flow(bp_id)[0]
        self.assertEqual(docs.build_document(self.db, f"task_flow:{flow['id']}")["flow"]["categories"],
                         [{"id": category.id, "name": "HR"}])
        self.sent.take()
        cats.delete_categories(self.db, [category.id], caller_id=self.owner.id, is_admin=False)
        self.assertEqual(self.sent.take(), {f"flow_blueprint:{bp_id}": ("upsert", "categories_changed"),
                                            f"task_flow:{flow['id']}": ("upsert", "blueprint_change_applied")})


class EventTests(_KnowledgeCase):
    def test_build_events_follow_the_upsert_and_delete_schemas(self):
        bp_id, _ = self._diamond()
        flow = self._flow(bp_id)[0]
        flow_row = self.db.get(svc.TaskFlowV2, flow["id"])
        marked = [
            {"document_id": f"task_flow:{flow['id']}", "document_type": "task_flow", "object_id": flow["id"],
             "operation": "upsert", "trigger": "task_status_changed"},
            {"document_id": "task_flow:999", "document_type": "task_flow", "object_id": 999,
             "operation": "upsert", "trigger": "created"},  # gone already: dropped
            {"document_id": f"task_flow:{flow['id'] + 50}", "document_type": "task_flow",
             "object_id": flow["id"] + 50, "operation": "delete", "trigger": "deleted",
             "component_id": flow_row.component_id, "flow_blueprint_id": bp_id},
            {"document_id": "flow_blueprint:77", "document_type": "flow_blueprint", "object_id": 77,
             "operation": "delete", "trigger": "deleted", "root_blueprint_id": 70, "version": 3},
        ]
        events = sync.build_events(self.db, marked)
        by_id = {e["document_id"]: e for e in events}
        self.assertEqual(set(by_id), {f"task_flow:{flow['id']}", f"task_flow:{flow['id'] + 50}", "flow_blueprint:77"})
        self.assertEqual(by_id[f"task_flow:{flow['id']}"]["trigger"], "task_status_changed")
        flow_delete = by_id[f"task_flow:{flow['id'] + 50}"]
        self.assertEqual(set(flow_delete), {"schema_version", "document_type", "document_id", "operation",
                                            "occurred_at", "trigger", "flow"})
        self.assertEqual(flow_delete["flow"], {"id": flow["id"] + 50, "component_id": flow_row.component_id,
                                               "flow_blueprint_id": bp_id})
        self.assertEqual(by_id["flow_blueprint:77"]["blueprint"], {"id": 77, "root_blueprint_id": 70, "version": 3})
        json.dumps(events)  # the wire format is plain JSON

    def test_send_events_posts_with_the_sync_token_and_retries(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(503 if len(calls) == 1 else 202, json={})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        settings = SimpleNamespace(AGENT_API_URL="http://agent.test/", AGENT_SYNC_TOKEN=SECRET,
                                   TASK_FLOW_KNOWLEDGE_SYNC_ENABLED=True)
        with patch.object(sync, "get_settings", return_value=settings), patch.object(sync.time, "sleep"):
            ok = sync.send_events([{"document_id": "task_flow:1", "operation": "delete"}], client=client)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(str(calls[0].url), "http://agent.test/task_flows/events")
        self.assertEqual(calls[0].headers["X-Sync-Token"], SECRET)
        self.assertEqual(json.loads(calls[0].content), {"events": [{"document_id": "task_flow:1",
                                                                    "operation": "delete"}]})

    def test_send_events_gives_up_on_client_errors_and_without_configuration(self):
        calls = []
        client = httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(422)))
        settings = SimpleNamespace(AGENT_API_URL="http://agent.test", AGENT_SYNC_TOKEN=SECRET,
                                   TASK_FLOW_KNOWLEDGE_SYNC_ENABLED=True)
        with patch.object(sync, "get_settings", return_value=settings):
            self.assertFalse(sync.send_events([{"document_id": "task_flow:1"}], client=client))
        self.assertEqual(len(calls), 1)
        for missing in (dict(AGENT_API_URL=None), dict(AGENT_SYNC_TOKEN=""), dict(TASK_FLOW_KNOWLEDGE_SYNC_ENABLED=False)):
            values = {"AGENT_API_URL": "http://agent.test", "AGENT_SYNC_TOKEN": SECRET,
                      "TASK_FLOW_KNOWLEDGE_SYNC_ENABLED": True, **missing}
            with patch.object(sync, "get_settings", return_value=SimpleNamespace(**values)):
                self.assertFalse(sync.send_events([{"document_id": "task_flow:1"}], client=client))
        self.assertEqual(len(calls), 1)


class AuthorizationTests(_KnowledgeCase):
    def setUp(self) -> None:
        super().setUp()
        self.bp_id, _ = self._diamond()
        self.flow = self._flow(self.bp_id)[0]  # owner: owner, assignee: alice
        self.flow_doc = f"task_flow:{self.flow['id']}"
        self.bp_doc = f"flow_blueprint:{self.bp_id}"
        self.carol = self._user("carol@renphil.org")
        self.db.commit()

    def _allowed(self, user, access, ids=None):
        return docs.authorized_document_ids(self.db, ids or [self.flow_doc, self.bp_doc],
                                            hub_user_id=user.id, access=access)

    def test_owner_assignee_editor_and_admin_see_the_flow(self):
        self.assertEqual(self._allowed(self.owner, VIEWER), [self.flow_doc, self.bp_doc])
        self.assertEqual(self._allowed(self.alice, VIEWER), [self.flow_doc, self.bp_doc])
        self.assertEqual(self._allowed(self.carol, EDITOR), [self.flow_doc, self.bp_doc])
        self.assertEqual(self._allowed(self.carol, ADMIN), [self.flow_doc, self.bp_doc])

    def test_other_viewers_only_see_blueprints(self):
        self.assertEqual(self._allowed(self.carol, VIEWER), [self.bp_doc])
        self.assertEqual(self._allowed(self.bob, VIEWER), [self.bp_doc])

    def test_no_component_view_hides_the_flow_even_from_its_owner(self):
        hidden = _Access(view=False)
        self.assertEqual(self._allowed(self.owner, hidden), [self.bp_doc])
        self.assertEqual(self._allowed(self.alice, hidden), [self.bp_doc])

    def test_assignee_removal_and_deletion_take_effect_immediately(self):
        svc.update_flow(self.db, self.flow["id"], caller_id=self.owner.id, is_admin=False,
                        can_edit_component=NO_EDIT, changes={"assignees": [self.bob.id]})
        self.assertEqual(self._allowed(self.alice, VIEWER), [self.bp_doc])
        self.assertEqual(self._allowed(self.bob, VIEWER), [self.flow_doc, self.bp_doc])
        svc.delete_flow(self.db, self.flow["id"], caller_id=self.owner.id, is_admin=False,
                        can_edit_component=NO_EDIT)
        self.assertEqual(self._allowed(self.owner, ADMIN), [self.bp_doc])
        bps.delete_blueprint(self.db, self.bp_id, caller_id=self.owner.id, is_admin=False)
        self.assertEqual(self._allowed(self.owner, ADMIN), [])

    def test_malformed_unknown_and_foreign_component_ids_are_refused(self):
        other = ComponentV2(link="tm", type="task_manager", props={}, gridstack_id=self.component.gridstack_id)
        self.db.add(other)
        self.db.flush()
        self.db.get(svc.TaskFlowV2, self.flow["id"]).component_id = other.id
        self.db.commit()
        ids = [self.flow_doc, "task_flow:999", "flow_blueprint:999", "tab:1", "task_flow:abc", self.bp_doc,
               self.bp_doc]
        self.assertEqual(self._allowed(self.owner, ADMIN, ids), [self.bp_doc])


def _signed(email: str) -> dict[str, str]:
    payload = {"v": 1, "iat": int(time.time()), "email": email, "roles": ["Hub Admin"]}
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(SECRET.encode(), b"renphil-airtable-personal-v1:" + encoded.encode(),
                         hashlib.sha256).hexdigest()
    return {"X-Sync-Token": SECRET, "X-RenPhil-Agent-Context": encoded, "X-RenPhil-Agent-Signature": signature}


class EndpointTests(_KnowledgeCase):
    def setUp(self) -> None:
        super().setUp()
        self.bp_id, _ = self._diamond()
        self.flow = self._flow(self.bp_id)[0]
        for user in (self.owner, self.alice, self.bob):
            user.has_signed_in = True
        self.db.commit()
        app.dependency_overrides[get_db_v2] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        settings = SimpleNamespace(AGENT_SYNC_TOKEN=SECRET)
        for target in (patch.object(agent_identity, "get_settings", return_value=settings),
                       patch.object(agent_access, "is_hub_admin", lambda *_a, **_k: False),
                       patch.object(agent_access, "resolve_viewer_access", lambda *_a, **_k: VIEWER)):
            target.start()
            self.addCleanup(target.stop)
        self.client = TestClient(app)

    def test_document_endpoint_requires_the_sync_token(self):
        url = f"/data/task-flows/knowledge/documents/task_flow:{self.flow['id']}"
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, headers={"X-Sync-Token": "wrong"}).status_code, 401)
        response = self.client.get(url, headers={"X-Sync-Token": SECRET})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["document_id"], f"task_flow:{self.flow['id']}")
        self.assertEqual(response.json()["trigger"], "reconciled")
        missing = self.client.get("/data/task-flows/knowledge/documents/task_flow:999",
                                  headers={"X-Sync-Token": SECRET})
        self.assertEqual(missing.status_code, 404)
        bad = self.client.get("/data/task-flows/knowledge/documents/tab:1", headers={"X-Sync-Token": SECRET})
        self.assertEqual(bad.status_code, 422)

    def test_manifest_endpoint(self):
        self.assertEqual(self.client.get("/data/task-flows/knowledge/manifest").status_code, 401)
        body = self.client.get("/data/task-flows/knowledge/manifest", headers={"X-Sync-Token": SECRET}).json()
        self.assertEqual(body["count"], 2)
        self.assertEqual({e["document_id"] for e in body["documents"]},
                         {f"flow_blueprint:{self.bp_id}", f"task_flow:{self.flow['id']}"})

    def test_access_endpoint_answers_for_the_signed_user_only(self):
        url = "/data/agent/access/task-flow-documents"
        ids = [f"task_flow:{self.flow['id']}", f"flow_blueprint:{self.bp_id}"]
        self.assertEqual(self.client.post(url, json={"document_ids": ids}).status_code, 401)
        self.assertEqual(self.client.post(url, json={"document_ids": ids},
                                          headers={"X-Sync-Token": SECRET}).status_code, 401)
        alice = self.client.post(url, json={"document_ids": ids}, headers=_signed("alice@renphil.org"))
        self.assertEqual(alice.status_code, 200, alice.text)
        self.assertEqual(alice.json(), {"email": "alice@renphil.org", "allowed_document_ids": ids})
        bob = self.client.post(url, json={"document_ids": ids}, headers=_signed("bob@renphil.org"))
        self.assertEqual(bob.json()["allowed_document_ids"], [f"flow_blueprint:{self.bp_id}"])
        # Not signed in to the Hub yet: refused, fail closed.
        self.db.query(svc.UserV2).filter(svc.UserV2.id == self.bob.id).update({"has_signed_in": False})
        self.db.commit()
        self.assertEqual(self.client.post(url, json={"document_ids": ids},
                                          headers=_signed("bob@renphil.org")).status_code, 403)
        too_many = self.client.post(url, json={"document_ids": ["task_flow:1"] * 201},
                                    headers=_signed("alice@renphil.org"))
        self.assertEqual(too_many.status_code, 422)


if __name__ == "__main__":
    unittest.main()
