from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "postgresql://localhost/validation")
os.environ.setdefault("DATABASE_URL_V2", "postgresql://localhost/validation_v2")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2  # noqa: E402
from app.db_v2.models.category import FlowCategoryV2, TaskCategoryV2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.gridstack import GridstackV2  # noqa: E402
from app.db_v2.models.hub import HubV2  # noqa: E402
from app.db_v2.models.nav_tab import NavTabV2  # noqa: E402
from app.db_v2.models.notification import NotificationV2  # noqa: E402
from app.db_v2.models.tab import TabV2  # noqa: E402
from app.db_v2.models.task import TaskPrerequisiteV2, TaskV2  # noqa: E402
from app.db_v2.models.task_flow import (  # noqa: E402
    BlueprintTaskPrerequisiteV2,
    BlueprintTaskV2,
    FlowBlueprintV2,
    TaskFlowV2,
)
from app.db_v2.models.user import UserV2  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db_v2.database import get_db_v2  # noqa: E402
from app.dependencies import (  # noqa: E402
    CurrentHubUser,
    ViewAsAccess,
    get_current_hub_user,
    get_view_as_access,
    get_view_as_anonymous,
    get_view_as_selection,
)
from app.main import app  # noqa: E402
from app.routers import categories as categories_router  # noqa: E402
from app.routers import flow_blueprints as flow_blueprints_router  # noqa: E402
from app.routers import task_flows as task_flows_router  # noqa: E402
from app.services import flow_blueprint_service as bps  # noqa: E402
from app.services import flow_category_service as cats  # noqa: E402
from app.services import task_flow_service as svc  # noqa: E402
from app.services import task_manager_service  # noqa: E402
from app.services.access_visibility_service import INVISIBLE, NodeVerdict  # noqa: E402
from app.services.task_flow_graph import (  # noqa: E402
    bridge_edges_on_removal,
    enabled_nodes,
    find_cycle,
    indirect_path,
    redundant_edges,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Access:
    def __init__(self, *, view=True, edit=False, admin=False):
        self.view, self.edit, self.full_access = view, edit, admin

    def verdict(self, node):
        if not self.view:
            return INVISIBLE
        return NodeVerdict(view=True, edit=self.edit, revealed=False)

    def is_granted(self, node):
        return self.view


VIEWER = _Access()
EDITOR = _Access(edit=True)
NO_EDIT = lambda _cid: False  # noqa: E731
APPLY = {"apply_to_existing_flows": "true"}


class GraphTests(unittest.TestCase):
    def test_find_cycle(self):
        self.assertIsNone(find_cycle({(2, 1), (3, 2), (3, 1)}))
        self.assertIsNotNone(find_cycle({(2, 1), (3, 2), (1, 3)}))
        self.assertIsNotNone(find_cycle({(1, 1)}))

    def test_redundant_and_bridge(self):
        chain = {(2, 1), (3, 2), (4, 3)}
        self.assertEqual(indirect_path(chain | {(4, 1)}, 4, 1), [4, 3, 2, 1])
        self.assertIsNone(indirect_path(chain, 3, 2))  # the direct edge alone
        self.assertEqual(redundant_edges(chain | {(4, 1), (3, 1)}), {(4, 1), (3, 1)})
        self.assertEqual(redundant_edges(chain), set())
        self.assertEqual(bridge_edges_on_removal({(2, 1), (3, 2)}, 2), {(3, 1)})
        self.assertEqual(bridge_edges_on_removal({(2, 1), (3, 2), (3, 1)}, 2), set())
        # 3 already reaches 1 through 4: no direct link is added.
        self.assertEqual(bridge_edges_on_removal({(2, 1), (3, 2), (3, 4), (4, 1)}, 2), set())
        self.assertEqual(bridge_edges_on_removal({(2, 1), (3, 2), (3, 4)}, 2), {(3, 1)})

    def test_enabled_nodes_are_transitive(self):
        edges = {(2, 1), (3, 2)}
        self.assertEqual(enabled_nodes([1, 2, 3], edges, []), {1})
        self.assertEqual(enabled_nodes([1, 2, 3], edges, [1]), {1, 2})
        # 2 is done but 1 isn't: 3 stays disabled.
        self.assertEqual(enabled_nodes([1, 2, 3], edges, [2]), {1})


class _DbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        event.listen(engine, "connect", lambda conn, _rec: conn.execute("PRAGMA foreign_keys=ON"))
        BaseV2.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine, autoflush=False)()  # same as SessionLocalV2
        self.db.add(HubV2(document_id="hub"))
        nav_tab = NavTabV2(slug="nav", title="Nav", order=0, protected=False)
        self.db.add(nav_tab)
        self.db.flush()
        tab = TabV2(document_id="tab", title="Tab", order=0, access_control={}, locked=False, locked_by="",
                    nav_tab_id=nav_tab.id)
        self.db.add(tab)
        self.db.flush()
        grid = GridstackV2(document_id="tab", name="Tab", settings={}, position=0, parent_id=None, parent_tab_id=tab.id)
        self.db.add(grid)
        self.db.flush()
        self.component = ComponentV2(link="tf", type="task_flow", props={}, gridstack_id=grid.id)
        self.db.add(self.component)
        self.owner = self._user("owner@renphil.org")
        self.alice = self._user("alice@renphil.org")
        self.bob = self._user("bob@renphil.org")
        self.db.commit()
        self.granted = {self.owner.id, self.alice.id, self.bob.id}
        patcher = patch.object(svc, "users_granted_on_node", lambda *_a, **_k: self.granted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.db.close()

    def _user(self, email):
        user = UserV2(name=email.split("@")[0].title(), work_email=email, created_at=NOW, updated_at=NOW)
        self.db.add(user)
        self.db.flush()
        return user

    def _blueprint(self, tasks=None, title="Onboarding"):
        tasks = tasks if tasks is not None else [
            {"key": "a", "title": "A"},
            {"key": "b", "title": "B", "prerequisite_keys": ["a"]},
            {"key": "c", "title": "C", "prerequisite_keys": ["b"]},
        ]
        result = bps.create_blueprint(self.db, caller_id=self.owner.id, title=title, description=None, tasks=tasks)
        ids = {t["title"]: t["id"] for t in result["tasks"]}
        return result["blueprint"]["id"], ids

    def _bp_edges(self):
        return {(r.task_id, r.prerequisite_task_id) for r in self.db.query(BlueprintTaskPrerequisiteV2).all()}

    def _flow(self, blueprint_id, **kwargs):
        args = dict(caller_id=self.owner.id, access=VIEWER, component_id=self.component.id,
                    flow_blueprint_id=blueprint_id, mode="1-person", is_on_hold=False,
                    assignee_ids=[self.alice.id], task_items=[])
        args.update(kwargs)
        return svc.create_flows(self.db, **args)

    def _task_by_title(self, flow, title):
        return next(t for t in flow["tasks"] if t["title"] == title)

    def _set_status(self, task_id, status, caller=None, is_admin=False):
        return svc.update_flow_task(self.db, task_id, caller_id=(caller or self.owner).id, is_admin=is_admin,
                                    can_edit_component=NO_EDIT, changes={"status": status})


class BlueprintTests(_DbTestCase):
    def test_create_and_list(self):
        bp_id, ids = self._blueprint()
        self.assertEqual(self._bp_edges(), {(ids["B"], ids["A"]), (ids["C"], ids["B"])})
        listed = bps.list_blueprint_tasks(self.db, bp_id)["tasks"]
        b = next(t for t in listed if t["id"] == ids["B"])
        self.assertEqual((b["prerequisite_task_ids"], b["dependent_task_ids"]), ([ids["A"]], [ids["C"]]))
        blueprint = bps.list_blueprints(self.db)[0]
        self.assertEqual(blueprint["owner"]["id"], self.owner.id)

    def test_create_refuses_cycle(self):
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._blueprint([{"key": "a", "title": "A", "prerequisite_keys": ["b"]},
                             {"key": "b", "title": "B", "prerequisite_keys": ["a"]}])
        self.assertEqual(ctx.exception.code, "PREREQUISITE_CYCLE")

    def test_insert_between_makes_direct_edge_transitive(self):
        bp_id, ids = self._blueprint([{"key": "a", "title": "A"},
                                      {"key": "c", "title": "C", "prerequisite_keys": ["a"]}])
        task = bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                         fields={"title": "B"}, prerequisite_task_ids=[ids["A"]],
                                         dependent_task_ids=[ids["C"]], apply_to_existing_flows=True)["task"]
        self.assertEqual(self._bp_edges(), {(task["id"], ids["A"]), (ids["C"], task["id"])})

    def test_insert_refuses_cycle(self):
        bp_id, ids = self._blueprint()
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                      fields={"title": "X"}, prerequisite_task_ids=[ids["C"]],
                                      dependent_task_ids=[ids["A"]], apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.code, "PREREQUISITE_CYCLE")

    def test_insert_requires_owner_and_same_blueprint(self):
        bp_id, ids = self._blueprint()
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.create_blueprint_task(self.db, caller_id=self.alice.id, is_admin=False, flow_blueprint_id=bp_id,
                                      fields={"title": "X"}, prerequisite_task_ids=[], dependent_task_ids=[],
                                      apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.status_code, 403)
        other_id, other = self._blueprint([{"key": "z", "title": "Z"}], title="Other")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                      fields={"title": "X"}, prerequisite_task_ids=[other["Z"]],
                                      dependent_task_ids=[], apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.code, "BLUEPRINT_TASK_MISMATCH")

    def test_refuses_direct_links_already_implied(self):
        bp_id, ids = self._blueprint()  # C -> B -> A
        manager = dict(caller_id=self.owner.id, is_admin=False, apply_to_existing_flows=True)
        attempts = [
            lambda: bps.update_blueprint_task(self.db, ids["C"],
                                              changes={"prerequisite_task_ids": [ids["B"], ids["A"]]}, **manager),
            lambda: bps.update_blueprint_task(self.db, ids["A"], changes={"dependent_task_ids": [ids["B"], ids["C"]]},
                                              **manager),
            lambda: bps.create_blueprint_task(self.db, flow_blueprint_id=bp_id, fields={"title": "D"},
                                              prerequisite_task_ids=[ids["A"], ids["B"]], dependent_task_ids=[],
                                              **manager),
            lambda: bps.create_blueprint_task(self.db, flow_blueprint_id=bp_id, fields={"title": "D"},
                                              prerequisite_task_ids=[], dependent_task_ids=[ids["B"], ids["C"]],
                                              **manager),
        ]
        messages = []
        for attempt in attempts:
            with self.assertRaises(svc.TaskFlowError) as ctx:
                attempt()
            self.assertEqual((ctx.exception.status_code, ctx.exception.code), (422, "REDUNDANT_PREREQUISITE"))
            messages.append(ctx.exception.message)
        self.assertTrue(messages[0].startswith("C already depends on A indirectly (C -> B -> A)"))
        self.assertTrue(messages[2].startswith("D already depends on A indirectly (D -> B -> A)"))
        self.assertEqual(self._bp_edges(), {(ids["B"], ids["A"]), (ids["C"], ids["B"])})  # nothing saved
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._blueprint([{"key": "a", "title": "A"}, {"key": "b", "title": "B", "prerequisite_keys": ["a"]},
                             {"key": "c", "title": "C", "prerequisite_keys": ["a", "b"]}], title="Other")
        self.assertEqual(ctx.exception.code, "REDUNDANT_PREREQUISITE")

    def test_delete_skips_links_already_implied(self):
        bp_id, ids = self._blueprint([{"key": "a", "title": "A"},
                                      {"key": "b", "title": "B", "prerequisite_keys": ["a"]},
                                      {"key": "x", "title": "X", "prerequisite_keys": ["a"]},
                                      {"key": "c", "title": "C", "prerequisite_keys": ["b", "x"]}])
        [flow] = self._flow(bp_id)
        bps.delete_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                  apply_to_existing_flows=True)
        # C still reaches A through X, so C -> A isn't added, in the blueprint or the flow.
        self.assertEqual(self._bp_edges(), {(ids["X"], ids["A"]), (ids["C"], ids["X"])})
        tasks = {t.title: t.id for t in self.db.query(TaskV2).filter(TaskV2.flow_id == flow["id"]).all()}
        flow_edges = {(r.task_id, r.prerequisite_task_id) for r in self.db.query(TaskPrerequisiteV2).all()}
        self.assertEqual(flow_edges, {(tasks["X"], tasks["A"]), (tasks["C"], tasks["X"])})

    def test_delete_refuses_a_relink_cycle(self):
        bp_id, ids = self._blueprint()  # C -> B -> A
        [flow] = self._flow(bp_id)
        tasks = {t["title"]: t["id"] for t in flow["tasks"]}
        # Bad data: the flow has A -> C too, so relinking C -> A on B's deletion would close a cycle.
        self.db.add(TaskPrerequisiteV2(task_id=tasks["A"], prerequisite_task_id=tasks["C"]))
        self.db.commit()
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.delete_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                      apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.code, "PREREQUISITE_CYCLE")
        self.assertIsNotNone(self.db.get(BlueprintTaskV2, ids["B"]))  # nothing saved

    def test_links_made_redundant_elsewhere_are_dropped(self):
        bp_id, ids = self._blueprint([{"key": "a", "title": "A"}, {"key": "b", "title": "B"},
                                      {"key": "c", "title": "C", "prerequisite_keys": ["b"]},
                                      {"key": "d", "title": "D", "prerequisite_keys": ["c", "a"]}])
        # B now requires A: D -> C -> B -> A makes D's direct link to A redundant.
        bps.update_blueprint_task(self.db, ids["B"], changes={"prerequisite_task_ids": [ids["A"]]},
                                  caller_id=self.owner.id, is_admin=False, apply_to_existing_flows=True)
        self.assertEqual(self._bp_edges(), {(ids["B"], ids["A"]), (ids["C"], ids["B"]), (ids["D"], ids["C"])})

    def test_delete_bridges_prerequisites(self):
        bp_id, ids = self._blueprint()
        bps.delete_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                  apply_to_existing_flows=True)
        self.assertEqual(self._bp_edges(), {(ids["C"], ids["A"])})

    def test_update_adds_and_removes_edges(self):
        bp_id, ids = self._blueprint([{"key": "a", "title": "A"}, {"key": "b", "title": "B"},
                                      {"key": "c", "title": "C", "prerequisite_keys": ["a"]}])
        # B joins between A and C: C -> A becomes transitive.
        bps.update_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                  changes={"prerequisite_task_ids": [ids["A"]], "dependent_task_ids": [ids["C"]]},
                                  apply_to_existing_flows=True)
        self.assertEqual(self._bp_edges(), {(ids["B"], ids["A"]), (ids["C"], ids["B"])})
        bps.update_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                  changes={"prerequisite_task_ids": []}, apply_to_existing_flows=True)
        self.assertEqual(self._bp_edges(), {(ids["C"], ids["B"])})
        with self.assertRaises(svc.TaskFlowError):
            bps.update_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                      changes={"prerequisite_task_ids": [ids["C"]]}, apply_to_existing_flows=True)


class FlowTests(_DbTestCase):
    def test_create_individual(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id)
        self.assertEqual((flow["status"], flow["mode"]), ("Pending", "1-person"))
        self.assertEqual(len(flow["tasks"]), 3)
        for task in flow["tasks"]:
            self.assertEqual([a["id"] for a in task["assignees"]], [self.alice.id])
        self.assertTrue(self._task_by_title(flow, "A")["is_enabled"])
        self.assertFalse(self._task_by_title(flow, "B")["is_enabled"])
        self.assertEqual(self.db.query(TaskPrerequisiteV2).count(), 2)

    def test_individual_refuses_two_assignees(self):
        bp_id, ids = self._blueprint()
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(bp_id, task_items=[{"blueprint_task_id": ids["A"], "assignee_ids": [self.bob.id]}])
        self.assertEqual(ctx.exception.code, "INVALID_ASSIGNEES")

    def test_blueprint_task_mismatch(self):
        bp_id, _ = self._blueprint()
        _, other = self._blueprint([{"key": "z", "title": "Z"}], title="Other")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(bp_id, task_items=[{"blueprint_task_id": other["Z"]}])
        self.assertEqual(ctx.exception.code, "BLUEPRINT_TASK_MISMATCH")

    def test_shared_assignee_rules(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id],
                            task_items=[{"blueprint_task_id": ids["A"], "assignee_ids": [self.bob.id]}])
        self.assertEqual({a["id"] for a in flow["assignees"]}, {self.alice.id, self.bob.id})
        self.assertEqual({a["id"] for a in self._task_by_title(flow, "A")["assignees"]}, {self.alice.id, self.bob.id})
        self.assertEqual([a["id"] for a in self._task_by_title(flow, "B")["assignees"]], [self.alice.id])

    def test_replica_creates_one_flow_per_assignee(self):
        bp_id, _ = self._blueprint()
        flows = self._flow(bp_id, mode="1-per-person", assignee_ids=[self.alice.id, self.bob.id])
        self.assertEqual(len(flows), 2)
        self.assertEqual([[a["id"] for a in f["assignees"]] for f in flows], [[self.alice.id], [self.bob.id]])

    def test_already_assigned_until_completed(self):
        bp_id, _ = self._blueprint([{"key": "a", "title": "A"}])
        [flow] = self._flow(bp_id)
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(bp_id)
        self.assertEqual(ctx.exception.code, "ALREADY_ASSIGNED")
        other = ComponentV2(link="tf2", type="task_flow", props={}, gridstack_id=self.component.gridstack_id)
        self.db.add(other)
        self.db.commit()
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(bp_id, component_id=other.id)
        self.assertEqual(ctx.exception.code, "ALREADY_ASSIGNED")
        self._set_status(flow["tasks"][0]["id"], "Skipped")  # a Skipped flow frees its assignees
        self.assertEqual(self.db.get(TaskFlowV2, flow["id"]).status, "Skipped")
        self.assertEqual(len(self._flow(bp_id, component_id=other.id)), 1)

    def test_assignee_needs_view(self):
        bp_id, _ = self._blueprint()
        self.granted = {self.owner.id}
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(bp_id)
        self.assertEqual(ctx.exception.code, "ASSIGNEE_NO_ACCESS")

    def _enabled(self, *task_ids):
        self.db.expire_all()
        return tuple(self.db.get(TaskV2, tid).is_enabled for tid in task_ids)

    def test_status_rules_and_flow_alignment(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        a, b, c = (self._task_by_title(flow, t)["id"] for t in "ABC")
        self.assertEqual(self._enabled(a, b, c), (True, False, False))
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._set_status(b, "In Progress")
        self.assertEqual(ctx.exception.code, "TASK_DISABLED")
        result = self._set_status(a, "In Progress", caller=self.alice)
        self.assertEqual(result["flow"]["status"], "In Progress")
        self._set_status(a, "Completed", caller=self.alice)
        self.assertEqual(self._enabled(a, b, c), (True, True, False))
        self._set_status(b, "Blocked")
        self.assertEqual(self.db.get(TaskFlowV2, flow["id"]).status, "Blocked")
        self._set_status(b, "Skipped", caller=self.alice)  # assignees may skip
        self.assertEqual(self._enabled(a, b, c), (True, True, True))
        result = self._set_status(c, "Completed")
        self.assertEqual(result["flow"]["status"], "Completed")

    def test_reopening_disables_every_dependent(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        a, b, c = (self._task_by_title(flow, t)["id"] for t in "ABC")
        self._set_status(a, "Completed")
        self._set_status(b, "Completed")
        self._set_status(c, "In Progress")
        self._set_status(a, "Pending")
        self.assertEqual(self._enabled(a, b, c), (True, False, False))
        self.assertEqual(self.db.get(TaskV2, c).status, "In Progress")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._set_status(c, "Completed")
        self.assertEqual(ctx.exception.code, "TASK_DISABLED")
        self._set_status(a, "Skipped")
        self.assertEqual(self._enabled(a, b, c), (True, True, True))

    def test_editor_can_skip(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        a = self._task_by_title(flow, "A")["id"]
        result = svc.update_flow_task(self.db, a, caller_id=self.bob.id, is_admin=False,
                                      can_edit_component=lambda _cid: True, changes={"status": "Skipped"})
        self.assertEqual(result["task"]["status"], "Skipped")

    def test_create_refuses_status_of_disabled_task(self):
        bp_id, ids = self._blueprint()
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(bp_id, task_items=[{"blueprint_task_id": ids["A"], "status": "Completed"},
                                          {"blueprint_task_id": ids["C"], "status": "In Progress"}])
        self.assertEqual(ctx.exception.code, "PREREQUISITES_INCOMPLETE")
        [flow] = self._flow(bp_id, task_items=[{"blueprint_task_id": ids["A"], "status": "Completed"},
                                               {"blueprint_task_id": ids["B"], "status": "Skipped"}])
        self.assertTrue(all(t["is_enabled"] for t in flow["tasks"]))

    def test_flow_status_is_only_computed(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id, task_items=[{"blueprint_task_id": ids["A"], "status": "Completed"}])
        self.assertEqual(flow["status"], "Pending")
        update = lambda changes, caller=self.owner: svc.update_flow(  # noqa: E731
            self.db, flow["id"], caller_id=caller.id, is_admin=False, can_edit_component=NO_EDIT, changes=changes)
        with self.assertRaises(svc.TaskFlowError) as ctx:
            update({"status": "Completed"})  # not an updatable field
        self.assertEqual(ctx.exception.code, "NO_CHANGES")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            update({"status": "Completed"}, self.alice)  # assignees can't update the flow
        self.assertEqual(ctx.exception.code, "FORBIDDEN")
        a, b, c = (self._task_by_title(flow, t)["id"] for t in "ABC")
        self._set_status(b, "Skipped")
        self._set_status(c, "Skipped")
        self.assertEqual(self.db.get(TaskFlowV2, flow["id"]).status, "Completed")  # Completed outranks Skipped
        self._set_status(a, "Skipped")
        self.assertEqual(self.db.get(TaskFlowV2, flow["id"]).status, "Skipped")

    def test_empty_flows(self):
        empty_bp, _ = self._blueprint([], title="Empty")
        [empty] = self._flow(empty_bp)
        self.assertEqual((empty["status"], empty["tasks"]), ("Pending", []))
        with self.assertRaises(svc.TaskFlowError) as ctx:  # an empty Pending flow still counts
            self._flow(empty_bp)
        self.assertEqual(ctx.exception.code, "ALREADY_ASSIGNED")
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id, task_items=[{"blueprint_task_id": ids[t], "status": "Completed"} for t in "ABC"])
        self.assertEqual(flow["status"], "Completed")
        for title in "ABC":
            bps.delete_blueprint_task(self.db, ids[title], caller_id=self.owner.id, is_admin=False,
                                      apply_to_existing_flows=True)
        self.assertEqual(self.db.get(TaskFlowV2, flow["id"]).status, "Completed")  # kept without tasks

    def test_update_flow_hold_status_mode(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id, mode="group")
        update = lambda changes: svc.update_flow(  # noqa: E731
            self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT, changes=changes)
        [held] = update({"is_on_hold": True})
        self.assertTrue(all(t["is_on_hold"] for t in held["tasks"]))
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._set_status(held["tasks"][0]["id"], "In Progress")
        self.assertEqual(ctx.exception.code, "TASK_ON_HOLD")
        [released] = update({"is_on_hold": False})
        self.assertFalse(any(t["is_on_hold"] for t in released["tasks"]))
        with self.assertRaises(svc.TaskFlowError) as ctx:
            svc.update_flow(self.db, flow["id"], caller_id=self.bob.id, is_admin=False,
                            can_edit_component=NO_EDIT, changes={"is_on_hold": True})
        self.assertEqual(ctx.exception.status_code, 403)

    def test_individual_to_replica_adds_flows(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        flows = svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False,
                                can_edit_component=NO_EDIT,
                                changes={"mode": "1-per-person", "assignees": [self.alice.id, self.bob.id]})
        self.assertEqual(len(flows), 2)
        self.assertEqual([a["id"] for a in flows[1]["assignees"]], [self.bob.id])

    def _update(self, flow_id, changes):
        return svc.update_flow(self.db, flow_id, caller_id=self.owner.id, is_admin=False,
                               can_edit_component=NO_EDIT, changes=changes)

    def test_mode_transitions_keep_statuses(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id, mode="1-per-person")
        self._set_status(self._task_by_title(flow, "A")["id"], "In Progress")
        for mode in ("1-person", "group", "1-person", "1-per-person", "group"):
            [updated] = self._update(flow["id"], {"mode": mode})
            self.assertEqual((updated["mode"], updated["status"]), (mode, "In Progress"))
            self.assertEqual(self._task_by_title(updated, "A")["status"], "In Progress")
        [shared] = self._update(flow["id"], {"assignees": [self.alice.id, self.bob.id]})
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._update(flow["id"], {"mode": "1-person"})
        self.assertEqual(ctx.exception.code, "INVALID_MODE_TRANSITION")
        with self.assertRaises(svc.TaskFlowError) as ctx:  # one assignee left after the change isn't enough
            self._update(flow["id"], {"mode": "1-person", "assignees": [self.alice.id]})
        self.assertEqual(ctx.exception.code, "INVALID_MODE_TRANSITION")

    def test_shared_to_replica(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id, self.bob.id])
        a, b = (self._task_by_title(flow, t)["id"] for t in "AB")
        for task_id, assignees in ((a, [self.bob.id]), (b, [])):
            svc.update_flow_task(self.db, task_id, caller_id=self.owner.id, is_admin=False,
                                 can_edit_component=NO_EDIT, changes={"assignees": assignees})
        self._set_status(a, "In Progress")
        kept, replica = self._update(flow["id"], {"mode": "1-per-person"})
        self.assertEqual((kept["id"], kept["mode"], kept["status"]), (flow["id"], "1-per-person", "In Progress"))
        self.assertEqual([u["id"] for u in kept["assignees"]], [self.alice.id])
        self.assertTrue(all([u["id"] for u in t["assignees"]] == [self.alice.id] for t in kept["tasks"]))
        self.assertEqual(self._task_by_title(kept, "A")["status"], "In Progress")
        self.assertEqual((replica["mode"], replica["status"]), ("1-per-person", "Pending"))
        self.assertEqual([u["id"] for u in replica["assignees"]], [self.bob.id])
        self.assertTrue(all(t["status"] == "Pending" for t in replica["tasks"]))

    def test_shared_to_replica_with_assignees(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id, self.bob.id])
        flows = self._update(flow["id"], {"mode": "1-per-person", "assignees": [self.owner.id, self.bob.id]})
        self.assertEqual([[u["id"] for u in f["assignees"]] for f in flows], [[self.bob.id], [self.owner.id]])
        self.assertEqual(flows[0]["id"], flow["id"])
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._update(flow["id"], {"assignees": [self.alice.id]})  # a 1-per-person flow keeps its assignee
        self.assertEqual(ctx.exception.code, "INVALID_ASSIGNEES")

    def test_task_assignee_change_in_shared_joins_flow(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id, mode="group")
        task_id = flow["tasks"][0]["id"]
        result = svc.update_flow_task(self.db, task_id, caller_id=self.owner.id, is_admin=False,
                                      can_edit_component=NO_EDIT, changes={"assignees": [self.alice.id, self.bob.id]})
        self.assertIn(self.bob.id, {a["id"] for a in result["flow"]["assignees"]})

    def test_blueprint_changes_propagate(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id)
        bps.update_blueprint_task(self.db, ids["A"], caller_id=self.owner.id, is_admin=False, changes={"title": "A2"},
                                  apply_to_existing_flows=True)
        self.assertEqual(self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == ids["A"]).one().title, "A2")
        new = bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                        fields={"title": "D"}, prerequisite_task_ids=[ids["C"]], dependent_task_ids=[],
                                        apply_to_existing_flows=True)["task"]
        instance = self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == new["id"]).one()
        self.assertEqual(instance.flow_id, flow["id"])
        c_instance = self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == ids["C"]).one()
        self.assertEqual(self.db.query(TaskPrerequisiteV2).filter_by(task_id=instance.id).one().prerequisite_task_id,
                         c_instance.id)
        bps.delete_blueprint_task(self.db, ids["B"], caller_id=self.owner.id, is_admin=False,
                                  apply_to_existing_flows=True)
        a_instance = self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == ids["A"]).one()
        self.assertEqual(self.db.query(TaskPrerequisiteV2).filter_by(task_id=c_instance.id).one().prerequisite_task_id,
                         a_instance.id)

    def test_structure_changes_update_enablement(self):
        bp_id, ids = self._blueprint([{"key": "a", "title": "A"},
                                      {"key": "c", "title": "C", "prerequisite_keys": ["a"]}])
        [flow] = self._flow(bp_id)
        a, c = (self._task_by_title(flow, t)["id"] for t in "AC")
        self._set_status(a, "Completed")
        self._set_status(c, "In Progress")
        # A new Pending B between A and C disables C; C keeps its status.
        new = bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                        fields={"title": "B"}, prerequisite_task_ids=[ids["A"]],
                                        dependent_task_ids=[ids["C"]], apply_to_existing_flows=True)["task"]
        b = self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == new["id"]).one().id
        self.assertEqual(self._enabled(a, b, c), (True, True, False))
        self.assertEqual(self.db.get(TaskV2, c).status, "In Progress")
        # Removing B re-links C to A, which is done: C is enabled again.
        bps.delete_blueprint_task(self.db, new["id"], caller_id=self.owner.id, is_admin=False,
                                  apply_to_existing_flows=True)
        self.assertEqual(self._enabled(a, c), (True, True))
        # A new prerequisite edge to a Pending task disables C.
        d = bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                      fields={"title": "D"}, prerequisite_task_ids=[], dependent_task_ids=[],
                                      apply_to_existing_flows=True)["task"]
        d_task = self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == d["id"]).one().id
        self.assertEqual(self._enabled(d_task, c), (True, True))
        bps.update_blueprint_task(self.db, ids["C"], caller_id=self.owner.id, is_admin=False,
                                  changes={"prerequisite_task_ids": [ids["A"], d["id"]]}, apply_to_existing_flows=True)
        self.assertEqual(self._enabled(c), (False,))

    def test_blueprint_task_permissions(self):
        bp_id, ids = self._blueprint()
        for call in (
            lambda admin: bps.update_blueprint(self.db, bp_id, caller_id=self.alice.id, is_admin=admin,
                                               changes={"title": "Renamed"}, apply_to_existing_flows=True),
            lambda admin: bps.create_blueprint_task(self.db, caller_id=self.alice.id, is_admin=admin,
                                                    flow_blueprint_id=bp_id, fields={"title": "X"},
                                                    prerequisite_task_ids=[], dependent_task_ids=[],
                                                    apply_to_existing_flows=True),
            lambda admin: bps.update_blueprint_task(self.db, ids["A"], caller_id=self.alice.id, is_admin=admin,
                                                    changes={"title": "A2"}, apply_to_existing_flows=True),
            lambda admin: bps.delete_blueprint_task(self.db, ids["C"], caller_id=self.alice.id, is_admin=admin,
                                                    apply_to_existing_flows=True),
        ):
            with self.assertRaises(svc.TaskFlowError) as ctx:
                call(False)
            self.assertEqual(ctx.exception.status_code, 403)
            call(True)

    def test_delete_blueprint_deletes_flows(self):
        bp_id, _ = self._blueprint()
        self._flow(bp_id)
        with self.assertRaises(svc.TaskFlowError):
            bps.delete_blueprint(self.db, bp_id, caller_id=self.alice.id, is_admin=False)
        bps.delete_blueprint(self.db, bp_id, caller_id=self.alice.id, is_admin=True)
        self.assertEqual(self.db.query(TaskFlowV2).count(), 0)
        self.assertEqual(self.db.query(TaskV2).count(), 0)

    def test_list_flows_visibility(self):
        bp_id, _ = self._blueprint()
        self._flow(bp_id)
        as_bob = svc.list_flows(self.db, self.component.id, caller_id=self.bob.id, access=VIEWER)
        self.assertEqual(as_bob["flows"], [])
        as_alice = svc.list_flows(self.db, self.component.id, caller_id=self.alice.id, access=VIEWER)
        self.assertEqual(len(as_alice["flows"]), 1)
        as_editor = svc.list_flows(self.db, self.component.id, caller_id=self.bob.id, access=EDITOR)
        self.assertTrue(as_editor["can_view_all_flows"])
        self.assertEqual(len(as_editor["flows"]), 1)

    def test_permission_flags_are_separate_from_state(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        as_alice = svc.list_flows(self.db, self.component.id, caller_id=self.alice.id, access=VIEWER)
        b = self._task_by_title(as_alice["flows"][0], "B")
        # Disabled, yet the assignee may edit (and skip) it once enabled.
        self.assertEqual((b["is_enabled"], b["can_edit_status"], b["can_skip"]), (False, True, True))
        svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT,
                        changes={"is_on_hold": True})
        as_owner = svc.list_flows(self.db, self.component.id, caller_id=self.owner.id, access=VIEWER)
        a = self._task_by_title(as_owner["flows"][0], "A")
        self.assertEqual((a["is_on_hold"], a["can_edit_status"], a["can_skip"]), (True, True, True))

    def test_flow_tasks_visibility_follows_view_as(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        read = lambda caller, access, anonymous=False: svc.list_flow_tasks(  # noqa: E731
            self.db, flow["id"], caller_id=caller.id, access=access, anonymous=anonymous)
        self.assertEqual(len(read(self.alice, VIEWER)["tasks"]), 3)
        for caller, access, anonymous in ((self.bob, VIEWER, False), (self.alice, VIEWER, True)):
            with self.assertRaises(svc.TaskFlowError) as ctx:
                read(caller, access, anonymous)
            self.assertEqual(ctx.exception.status_code, 403)
        # Edit through the selected pairs shows the flow, even anonymously.
        self.assertEqual(len(read(self.bob, EDITOR, True)["tasks"]), 3)
        anonymous_list = svc.list_flows(self.db, self.component.id, caller_id=self.bob.id, access=EDITOR,
                                        anonymous=True)
        self.assertEqual(len(anonymous_list["flows"]), 1)
        [listed] = anonymous_list["flows"]
        self.assertFalse(listed["can_manage"])  # nothing is editable anonymously
        self.assertFalse(any(t["can_edit_status"] or t["can_skip"] for t in listed["tasks"]))
        self.assertTrue(svc.list_flows(self.db, self.component.id, caller_id=self.bob.id,
                                       access=EDITOR)["flows"][0]["can_manage"])
        with self.assertRaises(svc.TaskFlowError) as ctx:
            read(self.alice, _Access(view=False))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_delete_component_flows(self):
        bp_id, _ = self._blueprint()
        [mine] = self._flow(bp_id)
        [bobs] = self._flow(bp_id, caller_id=self.bob.id, assignee_ids=[self.bob.id])
        delete = lambda ids, caller, access=VIEWER: svc.delete_component_flows(  # noqa: E731
            self.db, self.component.id, ids, caller_id=caller.id, access=access)
        both = [mine["id"], bobs["id"]]
        for ids, caller, access, code in (
            (both, self.owner, VIEWER, "FORBIDDEN"),  # not the owner of every flow
            ([*both, 999], self.bob, EDITOR, "FLOW_NOT_FOUND"),
        ):
            with self.assertRaises(svc.TaskFlowError) as ctx:
                delete(ids, caller, access)
            self.assertEqual(ctx.exception.code, code)
        self.assertEqual(self.db.query(TaskFlowV2).count(), 2)  # all or nothing
        self.assertEqual(delete([mine["id"]], self.owner), [mine["id"]])
        self.assertEqual(delete([bobs["id"]], self.alice, EDITOR), [bobs["id"]])
        self.assertEqual(self.db.query(TaskFlowV2).count(), 0)
        self.assertEqual(self.db.query(TaskV2).filter(TaskV2.flow_id.isnot(None)).count(), 0)
        self.assertEqual(len(bps.list_blueprint_tasks(self.db, bp_id)["tasks"]), 3)

    def test_task_manager_ignores_flow_tasks(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        with self.assertRaises(task_manager_service.TaskManagerError):
            task_manager_service.update_task(self.db, flow["tasks"][0]["id"], caller_id=self.owner.id,
                                             is_admin=True, can_edit_component=NO_EDIT, changes={"title": "x"})

    def test_component_with_flows_cannot_be_deleted(self):
        bp_id, _ = self._blueprint()
        self._flow(bp_id)
        with self.assertRaises(svc.TaskFlowHasFlowsError):
            svc.assert_no_linked_flows(self.db, [self.component.id])


class NotificationTests(_DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.carol = self._user("carol@renphil.org")
        self.db.commit()
        self.granted.add(self.carol.id)

    def _sent(self, user, kind=None):
        query = self.db.query(NotificationV2).filter(NotificationV2.recipient_email == user.email)
        if kind is not None:
            query = query.filter(NotificationV2.type == kind)
        return query.all()

    def _clear(self):
        self.db.query(NotificationV2).delete()
        self.db.commit()

    def test_creation_and_assignment(self):
        bp_id, ids = self._blueprint()
        self._clear()
        [flow] = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id, self.bob.id])
        self.assertEqual(len(self._sent(self.alice, "flow_task_assigned")), 3)
        self.assertEqual(self._sent(self.owner), [])  # the actor
        self.assertTrue(all(n.category == "tasks" and n.component_id == self.component.id
                            for n in self._sent(self.alice)))
        self._clear()
        svc.update_flow_task(self.db, self._task_by_title(flow, "A")["id"], caller_id=self.carol.id, is_admin=True,
                             can_edit_component=NO_EDIT, changes={"assignees": [self.alice.id]})
        self.assertEqual(len(self._sent(self.bob, "flow_task_unassigned")), 1)
        self.assertEqual(len(self._sent(self.owner, "flow_task_assignees_changed")), 1)
        self.assertEqual(self._sent(self.alice), [])
        settings = lambda **changes: bps.update_blueprint(  # noqa: E731
            self.db, bp_id, caller_id=self.owner.id, is_admin=False, changes=changes, apply_to_existing_flows=True)
        assign = lambda ids_: svc.update_flow_task(  # noqa: E731
            self.db, self._task_by_title(flow, "A")["id"], caller_id=self.carol.id, is_admin=True,
            can_edit_component=NO_EDIT, changes={"assignees": ids_})
        settings(notify_assignee_on_create_and_delete=False)
        self._clear()
        assign([self.alice.id, self.bob.id])
        self.assertEqual(self._sent(self.bob), [])  # shared by every task of the flow
        self.assertEqual(len(self._sent(self.owner, "flow_task_assignees_changed")), 1)
        settings(notify_flow_owners_on_assignment=False, notify_assignee_on_create_and_delete=True)
        self._clear()
        assign([self.alice.id])
        self.assertEqual(len(self._sent(self.bob, "flow_task_unassigned")), 1)
        self.assertEqual(self._sent(self.owner), [])

    def test_status_and_enablement(self):
        bp_id, ids = self._blueprint()
        bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False,
                             changes={"assignee_notification_cadence": "never"}, apply_to_existing_flows=True)
        [flow] = self._flow(bp_id)
        self._clear()
        self._set_status(self._task_by_title(flow, "A")["id"], "Completed", caller=self.alice)
        self.assertEqual(len(self._sent(self.owner, "flow_task_status_changed")), 1)
        self.assertEqual(self._sent(self.alice, "flow_task_status_changed"), [])  # the actor
        self.assertEqual(len(self._sent(self.owner, "flow_task_enabled")), 1)  # B
        self.assertEqual(self._sent(self.alice, "flow_task_enabled"), [])
        self._clear()
        self._set_status(self._task_by_title(flow, "B")["id"], "In Progress", caller=self.carol, is_admin=True)
        self.assertEqual(self._sent(self.alice, "flow_task_status_changed"), [])  # the cadence is never
        self.assertEqual(len(self._sent(self.owner, "flow_task_status_changed")), 1)  # the owner ignores cadence
        self._clear()
        self._set_status(self._task_by_title(flow, "B")["id"], "Completed", caller=self.alice)
        self.assertEqual(len(self._sent(self.owner, "flow_task_status_changed")), 1)
        self.assertEqual(len(self._sent(self.owner, "flow_task_enabled")), 1)  # C
        self._clear()
        self._set_status(self._task_by_title(flow, "A")["id"], "Pending")
        self.assertEqual(len(self._sent(self.alice, "flow_task_disabled")), 2)  # B and C

    def test_hold_mode_and_delete(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        self._set_status(self._task_by_title(flow, "A")["id"], "Completed")
        self._clear()
        update = lambda changes: svc.update_flow(  # noqa: E731
            self.db, flow["id"], caller_id=self.carol.id, is_admin=True, can_edit_component=NO_EDIT, changes=changes)
        update({"is_on_hold": True})
        self.assertEqual(len(self._sent(self.alice, "flow_on_hold")), 1)
        self.assertEqual(len(self._sent(self.owner, "flow_on_hold")), 1)
        update({"is_on_hold": False})
        self.assertEqual(len(self._sent(self.alice, "flow_released")), 1)
        update({"mode": "group"})
        self.assertEqual(len(self._sent(self.owner, "flow_mode_changed")), 1)
        self.assertEqual(self._sent(self.alice, "flow_mode_changed"), [])
        self._clear()
        svc.delete_flow(self.db, flow["id"], caller_id=self.carol.id, is_admin=True, can_edit_component=NO_EDIT)
        for user in (self.alice, self.owner):  # once per flow, not per task
            self.assertEqual(len(self._sent(user, "flow_deleted")), 1)
            self.assertEqual(self._sent(user, "flow_task_deleted"), [])

    def test_shared_to_replica(self):
        bp_id, _ = self._blueprint([{"key": "a", "title": "A"}])
        [flow] = self._flow(bp_id, mode="group", assignee_ids=[self.alice.id, self.bob.id])
        self._clear()
        svc.update_flow(self.db, flow["id"], caller_id=self.owner.id, is_admin=False, can_edit_component=NO_EDIT,
                        changes={"mode": "1-per-person"})
        self.assertEqual(len(self._sent(self.bob, "flow_task_unassigned")), 1)
        self.assertEqual(len(self._sent(self.bob, "flow_task_assigned")), 1)  # their new replica
        self.assertEqual(self._sent(self.alice), [])

    def test_blueprint_events(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id, caller_id=self.bob.id)
        self._clear()
        admin = dict(caller_id=self.carol.id, is_admin=True)
        bps.update_blueprint(self.db, bp_id, changes={"title": "Onboarding 2"}, **admin, apply_to_existing_flows=True)
        for user in (self.owner, self.bob):
            [n] = self._sent(user, "flow_blueprint_updated")
            self.assertEqual((n.link, n.component_id), ("/flow-blueprints", None))
        self.assertEqual(self._sent(self.alice), [])
        self._clear()
        bps.update_blueprint_task(self.db, ids["A"], changes={"title": "A2"}, **admin, apply_to_existing_flows=True)
        for user in (self.owner, self.bob, self.alice):
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 1)
        self._clear()
        cadence = lambda value: bps.update_blueprint(  # noqa: E731
            self.db, bp_id, changes={"assignee_notification_cadence": value}, **admin, apply_to_existing_flows=True)
        cadence("never")
        self.assertEqual(self.db.query(NotificationV2).all(), [])  # settings alone notify nobody
        bps.update_blueprint_task(self.db, ids["C"], changes={"prerequisite_task_ids": [ids["A"]]}, **admin,
                                  apply_to_existing_flows=True)
        self.assertEqual(self._sent(self.alice, "flow_task_updated"), [])  # the cadence is never
        for user in (self.owner, self.bob):  # owners regardless of the cadence: A, B and C
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 3)
        cadence("always")
        self._clear()
        new = bps.create_blueprint_task(self.db, flow_blueprint_id=bp_id, fields={"title": "D"},
                                        prerequisite_task_ids=[], dependent_task_ids=[], **admin,
                                        apply_to_existing_flows=True)["task"]
        self.assertEqual(len(self._sent(self.bob, "flow_blueprint_task_added")), 1)
        self.assertEqual(self._sent(self.bob, "flow_task_assignees_changed"), [])
        self.assertEqual(len(self._sent(self.alice, "flow_task_assigned")), 1)
        self._clear()
        bps.delete_blueprint_task(self.db, new["id"], **admin, apply_to_existing_flows=True)
        self.assertEqual(len(self._sent(self.owner, "flow_blueprint_task_removed")), 1)
        self.assertEqual(len(self._sent(self.alice, "flow_task_deleted")), 1)
        self.assertEqual(self._sent(self.bob, "flow_task_deleted"), [])
        self._clear()
        bps.delete_blueprint(self.db, bp_id, **admin)
        self.assertEqual(len(self._sent(self.bob, "flow_blueprint_deleted")), 1)
        self.assertEqual(len(self._sent(self.alice, "flow_deleted")), 1)
        self.assertEqual(self._sent(self.alice, "flow_task_deleted"), [])
        self.assertEqual(self._sent(self.bob, "flow_deleted"), [])  # the blueprint notification only


    def test_category_ids_in_updates_notify_once(self):
        bp_id, ids = self._blueprint()
        self._flow(bp_id, caller_id=self.bob.id)
        hr = cats.create_category(self.db, caller_id=self.carol.id, is_admin=False, name="HR", description=None)["id"]
        admin = dict(caller_id=self.carol.id, is_admin=True)
        self._clear()
        bps.update_blueprint(self.db, bp_id, changes={"title": "Onboarding 2", "category_ids": [hr]}, **admin,
                             apply_to_existing_flows=True)
        self.assertEqual(len(self._sent(self.owner, "flow_blueprint_updated")), 1)
        bps.update_blueprint_task(self.db, ids["A"], changes={"title": "A2", "category_ids": [hr]}, **admin,
                                  apply_to_existing_flows=True)
        for user in (self.owner, self.bob, self.alice):
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 1)
        self._clear()
        bps.update_blueprint(self.db, bp_id, changes={"category_ids": []}, **admin,
                             apply_to_existing_flows=True)  # A loses HR too
        for user in (self.owner, self.bob):
            self.assertEqual(len(self._sent(user, "flow_blueprint_updated")), 1)
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 1)
        self._clear()
        bps.update_blueprint(self.db, bp_id, changes={"category_ids": []}, **admin,
                             apply_to_existing_flows=True)  # no change
        self.assertEqual(self._sent(self.owner), [])

    def test_category_changes(self):
        bp_id, ids = self._blueprint()
        self._flow(bp_id, caller_id=self.bob.id)
        hr = cats.create_category(self.db, caller_id=self.carol.id, is_admin=False, name="HR", description=None)["id"]
        self._clear()
        admin = dict(caller_id=self.carol.id, is_admin=True)
        bps.assign_blueprint_categories(self.db, bp_id, [hr], **admin, apply_to_existing_flows=True)
        for user in (self.owner, self.bob):
            self.assertEqual(len(self._sent(user, "flow_blueprint_updated")), 1)
        self.assertEqual(self._sent(self.alice), [])
        bps.assign_blueprint_categories(self.db, bp_id, [hr], **admin,
                                        apply_to_existing_flows=True)  # no change, no notification
        self.assertEqual(len(self._sent(self.owner, "flow_blueprint_updated")), 1)
        bps.assign_task_categories(self.db, ids["A"], [hr], **admin, apply_to_existing_flows=True)
        for user in (self.owner, self.bob, self.alice):
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 1)
        self._clear()
        bps.revoke_blueprint_category(self.db, bp_id, hr, **admin,
                                      apply_to_existing_flows=True)  # the blueprint and task A
        for user in (self.owner, self.bob):
            self.assertEqual(len(self._sent(user, "flow_blueprint_updated")), 1)
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 1)
        self.assertEqual(len(self._sent(self.alice, "flow_task_updated")), 1)
        bps.assign_blueprint_categories(self.db, bp_id, [hr], **admin, apply_to_existing_flows=True)
        bps.assign_task_categories(self.db, ids["B"], [hr], **admin, apply_to_existing_flows=True)
        self._clear()
        cats.delete_categories(self.db, [hr], caller_id=self.carol.id, is_admin=False)
        for user in (self.owner, self.bob):
            self.assertEqual(len(self._sent(user, "flow_blueprint_updated")), 1)
            self.assertEqual(len(self._sent(user, "flow_task_updated")), 1)
        self.assertEqual(self._sent(self.carol), [])

    def test_messages_describe_the_change(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id, caller_id=self.bob.id)
        hr = cats.create_category(self.db, caller_id=self.carol.id, is_admin=False, name="HR", description=None)["id"]
        admin = dict(caller_id=self.carol.id, is_admin=True)

        def excerpt(user, kind):
            [n] = self._sent(user, kind)
            return n.excerpt

        self._clear()
        bps.update_blueprint(self.db, bp_id, changes={"title": "Onboarding 2", "category_ids": [hr]}, **admin,
                             apply_to_existing_flows=True)
        self.assertTrue(excerpt(self.bob, "flow_blueprint_updated").endswith(
            "updated the flow blueprint Onboarding 2: renamed it from Onboarding; added the category HR"))
        self._clear()
        bps.update_blueprint_task(self.db, ids["A"], **admin, changes={
            "title": "A2", "description": "Read it", "editable_by_assignee": False, "category_ids": [hr]},
            apply_to_existing_flows=True)
        self.assertTrue(excerpt(self.alice, "flow_task_updated").endswith(
            "updated the task A2 of the flow blueprint Onboarding 2: renamed it from A; added a description; "
            "stopped assignees from updating its status; added the category HR"))
        self._clear()
        bps.update_blueprint_task(self.db, ids["C"], changes={"prerequisite_task_ids": [ids["A"]]}, **admin,
                                  apply_to_existing_flows=True)
        by_task = {n.excerpt.split(" of the flow blueprint")[0].rsplit(" ", 1)[1]: n.excerpt.split(": ", 1)[1]
                   for n in self._sent(self.bob, "flow_task_updated")}
        self.assertEqual(by_task, {
            "A2": "added the dependent C",
            "B": "removed the dependent C",
            "C": "added the prerequisite A2; removed the prerequisite B",
        })
        self._clear()
        self._set_status(self._task_by_title(flow, "A")["id"], "Completed", caller=self.carol, is_admin=True)  # the snapshot predates the rename
        self.assertRegex(excerpt(self.bob, "flow_task_status_changed"),
                         r"changed the status of the task A2 in the flow Onboarding 2 from \w[\w ]* to Completed$")


class FlowOwnerSettingsTests(_DbTestCase):
    SETTINGS = bps.NOTIFICATION_SETTINGS
    _sent, _clear = NotificationTests._sent, NotificationTests._clear

    def setUp(self) -> None:
        super().setUp()
        self.carol = self._user("carol@renphil.org")
        self.db.commit()
        self.granted.add(self.carol.id)

    def _setup(self, **settings):
        """A blueprint (owner) with settings off; a flow owned by Bob, assigned to Alice."""
        bp_id, ids = self._blueprint()
        if settings:
            bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False, changes=settings,
                                 apply_to_existing_flows=True)
        [flow] = self._flow(bp_id, caller_id=self.bob.id)
        self._clear()
        return bp_id, ids, flow

    def test_defaults_and_updates(self):
        result = bps.create_blueprint(self.db, caller_id=self.owner.id, title="T", description=None, tasks=[],
                                      settings={"notify_flow_owners_on_hold": False})
        self.assertEqual(result["blueprint"]["notification_settings"], {
            "flow_owners": {s: s != "notify_flow_owners_on_hold" for s in bps.FLOW_OWNER_SETTINGS},
            "assignees": {"assignee_notification_cadence": "always", "notify_assignee_on_create_and_delete": True},
        })
        bp_id, _, _ = self._setup()
        admin = dict(caller_id=self.carol.id, is_admin=True)
        result = bps.update_blueprint(self.db, bp_id, changes={"notify_flow_owners_on_bp_change": False,
                                                               "assignee_notification_cadence": "on_status_change"},
                                      **admin, apply_to_existing_flows=True)
        self.assertFalse(result["created_version"])
        settings = result["blueprint"]["notification_settings"]
        self.assertFalse(settings["flow_owners"]["notify_flow_owners_on_bp_change"])
        self.assertEqual(settings["assignees"]["assignee_notification_cadence"], "on_status_change")
        self.assertEqual(self.db.query(NotificationV2).all(), [])  # settings changes notify no one
        result = bps.update_blueprint(self.db, bp_id, changes={"notify_flow_owners_on_hold": False}, **admin,
                                      apply_to_existing_flows=False)
        self.assertTrue(result["created_version"])
        version = result["blueprint"]["notification_settings"]
        self.assertFalse(version["flow_owners"]["notify_flow_owners_on_bp_change"])  # copied
        self.assertEqual(version["assignees"]["assignee_notification_cadence"], "on_status_change")
        self.assertFalse(version["flow_owners"]["notify_flow_owners_on_hold"])
        self.assertTrue(self.db.get(FlowBlueprintV2, bp_id).notify_flow_owners_on_hold)
        for bad in ({"notify_flow_owners_on_hold": None}, {"assignee_notification_cadence": "weekly"}):
            with self.assertRaises(svc.TaskFlowError):
                bps.update_blueprint(self.db, bp_id, changes=bad, **admin, apply_to_existing_flows=True)

    def test_flow_delete_settings(self):
        delete = lambda flow: svc.delete_flow(  # noqa: E731
            self.db, flow["id"], caller_id=self.carol.id, is_admin=True, can_edit_component=NO_EDIT)
        _, _, flow = self._setup(notify_flow_owners_on_flow_delete=False)
        delete(flow)
        self.assertEqual(self._sent(self.bob), [])
        self.assertEqual(len(self._sent(self.alice, "flow_deleted")), 1)
        bp_id, _ = self._blueprint(title="Other")
        bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False,
                             changes={"notify_assignee_on_create_and_delete": False}, apply_to_existing_flows=True)
        [flow] = self._flow(bp_id, caller_id=self.bob.id)
        self._clear()
        delete(flow)
        self.assertEqual(self._sent(self.alice), [])
        self.assertEqual(len(self._sent(self.bob, "flow_deleted")), 1)

    def test_mode_change_off(self):
        _, _, flow = self._setup(notify_flow_owners_on_mode_change=False)
        svc.update_flow(self.db, flow["id"], caller_id=self.carol.id, is_admin=True, can_edit_component=NO_EDIT,
                        changes={"mode": "group"})
        self.assertEqual(self._sent(self.bob, "flow_mode_changed"), [])

    def test_bp_change_off(self):
        bp_id, ids, flow = self._setup(notify_flow_owners_on_bp_change=False)
        admin = dict(caller_id=self.carol.id, is_admin=True, apply_to_existing_flows=True)
        bps.update_blueprint(self.db, bp_id, changes={"title": "Onboarding 2"}, **admin)
        bps.update_blueprint_task(self.db, ids["A"], changes={"title": "A2"}, **admin)
        bps.create_blueprint_task(self.db, flow_blueprint_id=bp_id, fields={"title": "D"},
                                  prerequisite_task_ids=[], dependent_task_ids=[], **admin)
        self.assertEqual(self._sent(self.bob), [])
        self.assertEqual(len(self._sent(self.owner)), 3)  # the blueprint owner
        self.assertEqual(len(self._sent(self.alice, "flow_task_updated")), 1)  # as assignee

    def test_status_and_enable_off(self):
        _, _, flow = self._setup(notify_flow_owners_on_task_status_change=False)
        self._set_status(self._task_by_title(flow, "A")["id"], "Completed", caller=self.carol, is_admin=True)
        self.assertEqual(self._sent(self.bob, "flow_task_status_changed"), [])
        self.assertEqual(len(self._sent(self.bob, "flow_task_enabled")), 1)
        self.assertEqual(len(self._sent(self.alice, "flow_task_status_changed")), 1)
        bp_id, _ = self._blueprint(title="Other")
        bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False,
                             changes={"notify_flow_owners_on_task_enable": False}, apply_to_existing_flows=True)
        [flow] = self._flow(bp_id, caller_id=self.bob.id)
        self._clear()
        self._set_status(self._task_by_title(flow, "A")["id"], "Completed", caller=self.carol, is_admin=True)
        self.assertEqual(self._sent(self.bob, "flow_task_enabled"), [])
        self.assertEqual(len(self._sent(self.bob, "flow_task_status_changed")), 1)
        self.assertEqual(len(self._sent(self.alice, "flow_task_enabled")), 1)

    def test_hold_off(self):
        off = {"notify_flow_owners_on_hold": False}
        solo_bp, _ = self._blueprint()
        shared_bp, _ = self._blueprint(title="Other")
        for bp_id in (solo_bp, shared_bp):
            bps.update_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False, changes=off,
                                 apply_to_existing_flows=True)
        [solo] = self._flow(solo_bp, caller_id=self.bob.id)
        [shared] = self._flow(shared_bp, caller_id=self.bob.id, mode="group",
                              assignee_ids=[self.alice.id, self.bob.id])
        self._clear()
        for flow in (solo, shared):
            svc.update_flow(self.db, flow["id"], caller_id=self.carol.id, is_admin=True, can_edit_component=NO_EDIT,
                            changes={"is_on_hold": True})
        self.assertEqual(len(self._sent(self.alice, "flow_on_hold")), 2)
        self.assertEqual(len(self._sent(self.bob, "flow_on_hold")), 1)  # as an assignee of the shared flow

class CategoryTests(_DbTestCase):
    def _category(self, name, caller=None):
        return cats.create_category(self.db, caller_id=(caller or self.owner).id, is_admin=False,
                                    name=name, description=None)["id"]

    def _assign_bp(self, bp_id, ids, caller=None, is_admin=False):
        return bps.assign_blueprint_categories(self.db, bp_id, ids, caller_id=(caller or self.owner).id,
                                               is_admin=is_admin, apply_to_existing_flows=True)

    def _assign_task(self, task_id, ids, caller=None, is_admin=False):
        return bps.assign_task_categories(self.db, task_id, ids, caller_id=(caller or self.owner).id,
                                          is_admin=is_admin, apply_to_existing_flows=True)

    def test_create_and_list(self):
        hr = self._category(" HR ")
        self._category("Finance", caller=self.alice)
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._category("hr")
        self.assertEqual(ctx.exception.code, "CATEGORY_EXISTS")
        listed = cats.list_categories(self.db, caller_id=self.owner.id, is_admin=False)
        self.assertEqual([(c["name"], c["can_delete"]) for c in listed], [("Finance", False), ("HR", True)])
        self.assertEqual(listed[1]["id"], hr)

    def test_assign_and_revoke(self):
        bp_id, ids = self._blueprint()
        hr, it = self._category("HR"), self._category("IT")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._assign_task(ids["A"], [hr])
        self.assertEqual(ctx.exception.code, "CATEGORY_NOT_ON_BLUEPRINT")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._assign_bp(bp_id, [999])
        self.assertEqual(ctx.exception.code, "CATEGORY_NOT_FOUND")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._assign_bp(bp_id, [hr], caller=self.alice)
        self.assertEqual(ctx.exception.code, "FORBIDDEN")
        self._assign_bp(bp_id, [hr, it, hr], caller=self.alice, is_admin=True)
        self.assertEqual(len(self._assign_bp(bp_id, [hr])["categories"]), 2)
        self._assign_task(ids["A"], [hr, it])
        self._assign_task(ids["B"], [hr])
        task = bps.list_blueprint_tasks(self.db, bp_id)["tasks"][0]
        self.assertEqual([c["name"] for c in task["categories"]], ["HR", "IT"])
        result = bps.revoke_task_category(self.db, ids["A"], it, caller_id=self.owner.id, is_admin=False,
                                          apply_to_existing_flows=True)
        self.assertEqual([c["id"] for c in result["categories"]], [hr])
        result = bps.revoke_blueprint_category(self.db, bp_id, hr, caller_id=self.owner.id, is_admin=False,
                                               apply_to_existing_flows=True)
        self.assertEqual([c["id"] for c in result["categories"]], [it])
        self.assertEqual(self.db.query(TaskCategoryV2).count(), 0)
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.revoke_task_category(self.db, ids["A"], hr, caller_id=self.owner.id, is_admin=False,
                                     apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.code, "CATEGORY_NOT_ASSIGNED")

    def test_flows_show_blueprint_categories(self):
        bp_id, ids = self._blueprint()
        hr = self._category("HR")
        self._assign_bp(bp_id, [hr])
        self._assign_task(ids["A"], [hr])
        [flow] = self._flow(bp_id)
        self.assertEqual(flow["categories"], [{"id": hr, "name": "HR"}])
        self.assertEqual(self._task_by_title(flow, "A")["categories"], [{"id": hr, "name": "HR"}])
        self.assertEqual(self._task_by_title(flow, "B")["categories"], [])
        bps.revoke_blueprint_category(self.db, bp_id, hr, caller_id=self.owner.id, is_admin=False,
                                      apply_to_existing_flows=True)
        [flow] = svc.list_flows(self.db, self.component.id, caller_id=self.owner.id, access=VIEWER)["flows"]
        self.assertEqual(flow["categories"], [])
        self.assertEqual(self._task_by_title(flow, "A")["categories"], [])

    def test_delete_categories(self):
        bp_id, ids = self._blueprint()
        hr, it = self._category("HR"), self._category("IT", caller=self.alice)
        self._assign_bp(bp_id, [hr, it])
        self._assign_task(ids["A"], [hr, it])
        with self.assertRaises(svc.TaskFlowError) as ctx:
            cats.delete_categories(self.db, [hr, it], caller_id=self.owner.id, is_admin=False)
        self.assertEqual(ctx.exception.code, "FORBIDDEN")
        self.assertEqual(self.db.query(FlowCategoryV2).count(), 2)
        self.assertEqual(cats.delete_categories(self.db, [hr], caller_id=self.owner.id, is_admin=False), [hr])
        self.assertEqual(cats.delete_categories(self.db, [it], caller_id=self.bob.id, is_admin=True), [it])
        self.assertEqual((self.db.query(FlowCategoryV2).count(), self.db.query(TaskCategoryV2).count()), (0, 0))

    def test_category_ids_in_create_and_update(self):
        hr, it = self._category("HR"), self._category("IT")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.create_blueprint(self.db, caller_id=self.owner.id, title="X", description=None, category_ids=[hr],
                                 tasks=[{"key": "a", "title": "A", "category_ids": [it]}])
        self.assertEqual(ctx.exception.code, "CATEGORY_NOT_ON_BLUEPRINT")
        result = bps.create_blueprint(self.db, caller_id=self.owner.id, title="X", description=None,
                                      category_ids=[hr, it, hr],
                                      tasks=[{"key": "a", "title": "A", "category_ids": [it]},
                                             {"key": "b", "title": "B", "prerequisite_keys": ["a"]}])
        bp_id = result["blueprint"]["id"]
        self.assertEqual([c["id"] for c in result["blueprint"]["categories"]], [hr, it])
        self.assertEqual([(t["key"], [c["id"] for c in t["categories"]]) for t in result["tasks"]],
                         [("a", [it]), ("b", [])])
        a, b = (t["id"] for t in result["tasks"])
        task = bps.create_blueprint_task(self.db, caller_id=self.owner.id, is_admin=False, flow_blueprint_id=bp_id,
                                         fields={"title": "C"}, prerequisite_task_ids=[b], dependent_task_ids=[],
                                         category_ids=[hr], apply_to_existing_flows=True)["task"]
        self.assertEqual([c["id"] for c in task["categories"]], [hr])
        manager = dict(caller_id=self.owner.id, is_admin=False)
        task = bps.update_blueprint_task(self.db, b, changes={"category_ids": [hr, it]}, **manager,
                                         apply_to_existing_flows=True)["task"]
        self.assertEqual([c["id"] for c in task["categories"]], [hr, it])
        task = bps.update_blueprint_task(self.db, b, changes={"category_ids": [it]}, **manager,
                                         apply_to_existing_flows=True)["task"]
        self.assertEqual([c["id"] for c in task["categories"]], [it])
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.update_blueprint_task(self.db, b, changes={"category_ids": [999]}, **manager,
                                      apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.code, "CATEGORY_NOT_FOUND")
        result = bps.update_blueprint(self.db, bp_id, changes={"category_ids": [hr]}, **manager,
                                      apply_to_existing_flows=True)
        self.assertEqual([c["id"] for c in result["blueprint"]["categories"]], [hr])
        self.assertEqual({t["title"]: [c["id"] for c in t["categories"]] for t in result["tasks"]},
                         {"A": [], "B": [], "C": [hr]})
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.update_blueprint_task(self.db, a, changes={"category_ids": [it]}, **manager,
                                      apply_to_existing_flows=True)
        self.assertEqual(ctx.exception.code, "CATEGORY_NOT_ON_BLUEPRINT")

    def test_deleting_blueprint_and_task_drops_links(self):
        bp_id, ids = self._blueprint()
        hr = self._category("HR")
        self._assign_bp(bp_id, [hr])
        self._assign_task(ids["A"], [hr])
        self._assign_task(ids["B"], [hr])
        bps.delete_blueprint_task(self.db, ids["A"], caller_id=self.owner.id, is_admin=False,
                                  apply_to_existing_flows=True)
        self.assertEqual(self.db.query(TaskCategoryV2).count(), 1)
        bps.delete_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False)
        self.assertEqual((self.db.query(FlowCategoryV2).count(), self.db.query(TaskCategoryV2).count()), (0, 0))
        self.assertEqual(len(cats.list_categories(self.db, caller_id=self.owner.id, is_admin=False)), 1)


class VersionTests(_DbTestCase):
    def _versions(self, root_id):
        return {b.version: b for b in self.db.query(FlowBlueprintV2).filter(
            FlowBlueprintV2.root_blueprint_id == root_id).all()}

    def _rename(self, task_id, title, apply, caller=None, is_admin=False):
        return bps.update_blueprint_task(self.db, task_id, caller_id=(caller or self.owner).id, is_admin=is_admin,
                                         changes={"title": title}, apply_to_existing_flows=apply)

    def test_in_place_when_applied_or_without_flows(self):
        bp_id, ids = self._blueprint()
        result = self._rename(ids["A"], "A1", apply=False)  # no flows yet
        self.assertEqual((result["task"]["id"], result["created_version"]), (ids["A"], False))
        [flow] = self._flow(bp_id)
        result = self._rename(ids["A"], "A2", apply=True)
        self.assertFalse(result["created_version"])
        self.assertEqual(self.db.query(TaskV2).filter(TaskV2.blueprint_task_id == ids["A"]).one().title, "A2")
        self.assertEqual(list(self._versions(bp_id)), [1])

    def test_new_version_leaves_flows_alone(self):
        bp_id, ids = self._blueprint()
        hr = cats.create_category(self.db, caller_id=self.owner.id, is_admin=False, name="HR", description=None)["id"]
        bps.assign_blueprint_categories(self.db, bp_id, [hr], caller_id=self.owner.id, is_admin=False,
                                        apply_to_existing_flows=True)
        bps.assign_task_categories(self.db, ids["B"], [hr], caller_id=self.owner.id, is_admin=False,
                                   apply_to_existing_flows=True)
        [flow] = self._flow(bp_id)
        result = self._rename(ids["A"], "A2", apply=False)
        self.assertTrue(result["created_version"])
        v1, v2 = self._versions(bp_id)[1], self._versions(bp_id)[2]
        self.assertEqual((v2.root_blueprint_id, v2.based_on_blueprint_id, v2.owner_id), (bp_id, bp_id, self.owner.id))
        self.assertEqual(result["task"]["flow_blueprint_id"], v2.id)
        new_tasks = {t["title"]: t for t in bps.list_blueprint_tasks(self.db, v2.id)["tasks"]}
        self.assertEqual(set(new_tasks), {"A2", "B", "C"})
        self.assertEqual(new_tasks["C"]["prerequisite_task_ids"], [new_tasks["B"]["id"]])
        self.assertEqual([c["id"] for c in new_tasks["B"]["categories"]], [hr])
        self.assertEqual(v2.title, "Onboarding (v2)")
        payload = bps.update_blueprint(self.db, v2.id, changes={"title": "Onboarding (v2)"}, caller_id=self.owner.id,
                                       is_admin=False, apply_to_existing_flows=False)  # no change
        self.assertEqual(payload["blueprint"]["categories"], [{"id": hr, "name": "HR"}])
        # v1 and its flow are untouched.
        self.assertEqual(self.db.get(BlueprintTaskV2, ids["A"]).title, "A")
        [flow] = svc.list_flows(self.db, self.component.id, caller_id=self.owner.id, access=VIEWER)["flows"]
        self.assertEqual((flow["flow_blueprint_id"], flow["flow_blueprint_version"]), (v1.id, 1))
        self.assertEqual({t["title"] for t in flow["tasks"]}, {"A", "B", "C"})

    def test_versions_of_versions_share_the_root(self):
        bp_id, ids = self._blueprint()
        self._flow(bp_id)
        v2_task = self._rename(ids["A"], "A2", apply=False)["task"]
        v2_id = v2_task["flow_blueprint_id"]
        self._flow(v2_id, assignee_ids=[self.bob.id])
        v3_id = self._rename(v2_task["id"], "A3", apply=False)["task"]["flow_blueprint_id"]
        v4_id = self._rename(ids["A"], "A4", apply=False)["task"]["flow_blueprint_id"]
        versions = self._versions(bp_id)
        self.assertEqual({n: (b.id, b.based_on_blueprint_id) for n, b in versions.items()},
                         {1: (bp_id, None), 2: (v2_id, bp_id), 3: (v3_id, v2_id), 4: (v4_id, bp_id)})
        listed = [(b["root_blueprint_id"], b["version"]) for b in bps.list_blueprints(self.db)]
        self.assertEqual(listed, [(bp_id, 1), (bp_id, 2), (bp_id, 3), (bp_id, 4)])

    def test_every_edit_can_create_a_version(self):
        bp_id, ids = self._blueprint()
        hr = cats.create_category(self.db, caller_id=self.owner.id, is_admin=False, name="HR", description=None)["id"]
        self._flow(bp_id)
        manager = dict(caller_id=self.owner.id, is_admin=False, apply_to_existing_flows=False)
        results = [
            bps.update_blueprint(self.db, bp_id, changes={"category_ids": [hr]}, **manager),
            bps.create_blueprint_task(self.db, flow_blueprint_id=bp_id, fields={"title": "D"},
                                      prerequisite_task_ids=[ids["C"]], dependent_task_ids=[], **manager),
            bps.update_blueprint_task(self.db, ids["C"], changes={"prerequisite_task_ids": [ids["A"]]}, **manager),
            bps.delete_blueprint_task(self.db, ids["B"], **manager),
            bps.assign_blueprint_categories(self.db, bp_id, [hr], **manager),
        ]
        self.assertTrue(all(r["created_version"] for r in results))
        deleted = results[3]
        self.assertNotEqual(deleted["deleted_id"], ids["B"])
        self.assertIsNone(self.db.get(BlueprintTaskV2, deleted["deleted_id"]))
        self.assertIsNotNone(self.db.get(BlueprintTaskV2, ids["B"]))
        self.assertEqual(sorted(self._versions(bp_id)), [1, 2, 3, 4, 5, 6])
        # v1 still has its three tasks, edges and no category.
        self.assertEqual(len(bps.list_blueprint_tasks(self.db, bp_id)["tasks"]), 3)
        self.assertLessEqual({(ids["B"], ids["A"]), (ids["C"], ids["B"])}, self._bp_edges())
        self.assertEqual(bps.list_blueprints(self.db)[0]["categories"], [])
        applied = {**manager, "apply_to_existing_flows": True}
        bps.assign_blueprint_categories(self.db, bp_id, [hr], **applied)
        self.assertTrue(bps.assign_task_categories(self.db, ids["A"], [hr], **manager)["created_version"])
        self.assertFalse(bps.assign_task_categories(self.db, ids["A"], [hr], **applied)["created_version"])
        self.assertTrue(bps.revoke_task_category(self.db, ids["A"], hr, **manager)["created_version"])
        self.assertTrue(bps.revoke_blueprint_category(self.db, bp_id, hr, **manager)["created_version"])
        self.assertEqual(sorted(self._versions(bp_id)), list(range(1, 10)))
        self.assertEqual(self.db.get(BlueprintTaskV2, ids["A"]).flow_blueprint_id, bp_id)

    def test_assignment_limit_covers_every_version(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id)  # alice
        v2_id = self._rename(ids["A"], "A2", apply=False)["task"]["flow_blueprint_id"]
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._flow(v2_id)
        self.assertEqual(ctx.exception.code, "ALREADY_ASSIGNED")
        for task in flow["tasks"]:
            self._set_status(task["id"], "Completed")
        self._flow(v2_id)  # her v1 flow is done

    def test_titles_are_unique_across_blueprints_and_versions(self):
        bp_id, ids = self._blueprint()
        for title in ("Onboarding", " onboarding "):
            with self.assertRaises(svc.TaskFlowError) as ctx:
                self._blueprint(title=title)
            self.assertEqual((ctx.exception.status_code, ctx.exception.code), (409, "BLUEPRINT_TITLE_EXISTS"))
        other_id, _ = self._blueprint(title="Offboarding")
        manager = dict(caller_id=self.owner.id, is_admin=False)
        with self.assertRaises(svc.TaskFlowError) as ctx:
            bps.update_blueprint(self.db, other_id, changes={"title": "ONBOARDING"}, apply_to_existing_flows=True,
                                 **manager)
        self.assertEqual(ctx.exception.code, "BLUEPRINT_TITLE_EXISTS")
        # A version is titled after its source, with its own number.
        self._flow(bp_id)
        v2 = self._rename(ids["A"], "A2", apply=False)["task"]["flow_blueprint_id"]
        self.assertEqual(self.db.get(FlowBlueprintV2, v2).title, "Onboarding (v2)")
        self._flow(v2, assignee_ids=[self.bob.id])
        v3_task = bps.list_blueprint_tasks(self.db, v2)["tasks"][0]["id"]
        v3 = self._rename(v3_task, "A3", apply=False)["task"]["flow_blueprint_id"]
        self.assertEqual(self.db.get(FlowBlueprintV2, v3).title, "Onboarding (v3)")
        # Versions can't take each other's titles, in any case.
        for title in ("onboarding", "Onboarding (V2)"):
            with self.assertRaises(svc.TaskFlowError):
                bps.update_blueprint(self.db, v3, changes={"title": title}, apply_to_existing_flows=True, **manager)
        # Renaming with a new version: the source keeps its title, so a case change is refused too.
        with self.assertRaises(svc.TaskFlowError):
            bps.update_blueprint(self.db, bp_id, changes={"title": "ONBOARDING"}, apply_to_existing_flows=False,
                                 **manager)
        result = bps.update_blueprint(self.db, bp_id, changes={"title": "Welcome"}, apply_to_existing_flows=False,
                                      **manager)
        self.assertEqual((result["created_version"], result["blueprint"]["title"], result["blueprint"]["version"]),
                         (True, "Welcome", 4))
        self.assertEqual(self.db.get(FlowBlueprintV2, bp_id).title, "Onboarding")
        # A version whose title is taken isn't created.
        self._blueprint(title="Onboarding (v5)")
        with self.assertRaises(svc.TaskFlowError) as ctx:
            self._rename(ids["A"], "A5", apply=False)
        self.assertEqual(ctx.exception.code, "BLUEPRINT_TITLE_EXISTS")
        self.assertEqual(sorted(self._versions(bp_id)), [1, 2, 3, 4])

    def test_delete_one_version(self):
        bp_id, ids = self._blueprint()
        [flow] = self._flow(bp_id)
        v2 = self._rename(ids["A"], "A2", apply=False)["task"]["flow_blueprint_id"]
        v3 = self._rename(ids["A"], "A3", apply=False)["task"]["flow_blueprint_id"]
        bps.delete_blueprint(self.db, bp_id, caller_id=self.owner.id, is_admin=False)
        self.assertIsNone(self.db.get(TaskFlowV2, flow["id"]))
        self.assertEqual({b.id: (b.root_blueprint_id, b.based_on_blueprint_id, b.version)
                          for b in self.db.query(FlowBlueprintV2).all()},
                         {v2: (v2, None, 2), v3: (v2, None, 3)})

    def test_notifications(self):
        carol = self._user("carol@renphil.org")
        self.db.commit()
        bp_id, ids = self._blueprint()
        self._flow(bp_id, caller_id=self.bob.id)
        self.db.query(NotificationV2).delete()
        self.db.commit()
        v2_task = self._rename(ids["A"], "A2", apply=False, caller=carol, is_admin=True)["task"]
        # Carol owns the new version and its tasks.
        v2 = self.db.get(FlowBlueprintV2, v2_task["flow_blueprint_id"])
        self.assertEqual(v2.owner_id, carol.id)
        self.assertEqual({t["owner"]["id"] for t in bps.list_blueprint_tasks(self.db, v2.id)["tasks"]}, {carol.id})
        self.assertEqual(self.db.get(FlowBlueprintV2, bp_id).owner_id, self.owner.id)
        # Only the base version's owner hears of it; the flow is left alone.
        sent = {(n.recipient_email, n.type): n.excerpt for n in self.db.query(NotificationV2).all()}
        self.assertEqual(set(sent), {(self.owner.email, "flow_blueprint_version_created")})
        self.assertTrue(sent[(self.owner.email, "flow_blueprint_version_created")].endswith(
            "created the flow blueprint Onboarding (v2), a new version of Onboarding"))
        # A version made by its own owner notifies nobody.
        self.db.query(NotificationV2).delete()
        self._flow(v2.id, caller_id=carol.id, assignee_ids=[self.bob.id])
        self._rename(v2_task["id"], "A3", apply=False, caller=carol)
        self.assertEqual(self.db.query(NotificationV2).filter(
            NotificationV2.type == "flow_blueprint_version_created").count(), 0)


class RouterTests(_DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        caller = CurrentHubUser(info=None, hub_user_id=self.owner.id, email="owner@renphil.org")
        app.dependency_overrides[get_db_v2] = lambda: self.db
        app.dependency_overrides[get_current_hub_user] = lambda: caller
        app.dependency_overrides[get_view_as_access] = lambda: ViewAsAccess(access=VIEWER, view_as=False)
        app.dependency_overrides[get_view_as_selection] = lambda: None
        self.addCleanup(app.dependency_overrides.clear)
        for module, target, value in ((task_flows_router, "is_hub_admin", False),
                                      (task_flows_router, "granted_single_node", False),
                                      (flow_blueprints_router, "is_hub_admin", False),
                                      (categories_router, "is_hub_admin", False)):
            patcher = patch.object(module, target, lambda *_a, _v=value, **_k: _v)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def test_round_trip(self):
        r = self.client.post("/v2/flow-blueprints", json={
            "title": "Onboarding",
            "tasks": [{"key": "a", "title": "A"}, {"key": "b", "title": "B", "prerequisite_keys": ["a"]}],
        })
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual([t["key"] for t in r.json()["tasks"]], ["a", "b"])
        bp_id = r.json()["blueprint"]["id"]
        self.assertEqual(self.client.get("/v2/flow-blueprints").json()["blueprints"][0]["id"], bp_id)
        self.assertEqual(len(self.client.get(f"/v2/flow-blueprints/{bp_id}/tasks").json()["tasks"]), 2)
        r = self.client.post("/v2/task-flows/flows", json={
            "component_id": self.component.id, "flow_blueprint_id": bp_id, "assignees": [self.alice.id],
        })
        self.assertEqual(r.status_code, 201, r.text)
        flow = r.json()["flows"][0]
        r = self.client.patch(f"/v2/task-flows/tasks/{flow['tasks'][1]['id']}", json={"status": "Completed"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["code"], "TASK_DISABLED")
        r = self.client.patch(f"/v2/task-flows/tasks/{flow['tasks'][0]['id']}", json={"status": "In Progress"})
        self.assertEqual(r.json()["flow"]["status"], "In Progress", r.text)
        r = self.client.get(f"/v2/task-flows/components/{self.component.id}/flows")
        self.assertEqual(len(r.json()["flows"]), 1, r.text)
        self.assertEqual(self.client.get(f"/v2/task-flows/flows/{flow['id']}/tasks").status_code, 200)
        r = self.client.patch(f"/v2/task-flows/flows/{flow['id']}", json={"is_on_hold": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.delete(f"/v2/task-flows/flows/{flow['id']}").status_code, 200)
        self.assertEqual(self.client.delete(f"/v2/flow-blueprints/{bp_id}").status_code, 200)


    def test_delete_component_flows_route(self):
        bp_id, _ = self._blueprint()
        [flow] = self._flow(bp_id)
        url = f"/v2/task-flows/components/{self.component.id}/flows"
        app.dependency_overrides[get_view_as_anonymous] = lambda: True
        app.dependency_overrides[get_view_as_access] = lambda: ViewAsAccess(access=EDITOR, view_as=True)
        for path in (url, f"/v2/task-flows/flows/{flow['id']}"):
            r = self.client.request("DELETE", path, json={"flow_ids": [flow["id"]]})
            self.assertEqual(r.status_code, 403, r.text)
            self.assertEqual(r.json()["detail"]["code"], "VIEW_AS_ANONYMOUS_READ_ONLY")
        app.dependency_overrides[get_view_as_access] = lambda: ViewAsAccess(access=VIEWER, view_as=False)
        app.dependency_overrides[get_view_as_anonymous] = lambda: False
        r = self.client.request("DELETE", url, json={"flow_ids": [flow["id"]]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["deleted_ids"], [flow["id"]])


    def test_blueprint_writes_under_view_as(self):
        bp_id, ids = self._blueprint()
        app.dependency_overrides[get_view_as_anonymous] = lambda: True
        q = "?apply_to_existing_flows=true"
        for method, path, body in (
            ("POST", "/v2/flow-blueprints", {"title": "New"}),
            ("PATCH", f"/v2/flow-blueprints/{bp_id}{q}", {"title": "Renamed"}),
            ("DELETE", f"/v2/flow-blueprints/{bp_id}", None),
            ("POST", f"/v2/flow-blueprints/tasks{q}", {"flow_blueprint_id": bp_id, "title": "D"}),
            ("PATCH", f"/v2/flow-blueprints/tasks/{ids['A']}{q}", {"title": "A2"}),
            ("DELETE", f"/v2/flow-blueprints/tasks/{ids['A']}{q}", None),
            ("POST", f"/v2/flow-blueprints/{bp_id}/categories{q}", {"category_ids": [1]}),
        ):
            r = self.client.request(method, path, json=body)
            self.assertEqual(r.status_code, 403, f"{method} {path}: {r.text}")
            self.assertEqual(r.json()["detail"]["code"], "VIEW_AS_ANONYMOUS_READ_ONLY")
        self.assertEqual(self.client.get("/v2/flow-blueprints?anonymous=true").status_code, 200)
        app.dependency_overrides[get_view_as_anonymous] = lambda: False
        # Someone else's blueprint: editable only when the selected pairs are Admin on All Scopes.
        other = bps.create_blueprint(self.db, caller_id=self.alice.id, title="Theirs", description=None, tasks=[])
        url = f"/v2/flow-blueprints/{other['blueprint']['id']}{q}"
        app.dependency_overrides[get_view_as_selection] = lambda: SimpleNamespace(targets=[], view_as_from=None)
        for admin, status in ((False, 403), (True, 200)):
            with patch.object(flow_blueprints_router.view_as_service, "any_pair_is_hub_admin",
                              lambda *_a, _v=admin, **_k: _v):
                r = self.client.patch(url, json={"description": "x"})
            self.assertEqual(r.status_code, status, r.text)

    def test_edits_require_apply_to_existing_flows(self):
        bp_id, ids = self._blueprint()
        r = self.client.patch(f"/v2/flow-blueprints/{bp_id}", json={"title": "X"})
        self.assertEqual(r.status_code, 422)
        r = self.client.patch(f"/v2/flow-blueprints/{bp_id}", params={"apply_to_existing_flows": "false"},
                              json={"title": "X"})
        self.assertEqual((r.status_code, r.json()["created_version"], r.json()["blueprint"]["version"]),
                         (200, False, 1))
        r = self.client.delete(f"/v2/flow-blueprints/tasks/{ids['C']}", params=APPLY)
        self.assertEqual(r.json(), {"success": True, "deleted_id": ids["C"], "flow_blueprint_id": bp_id,
                                    "created_version": False})

    def test_notification_settings_route(self):
        r = self.client.post("/v2/flow-blueprints", json={
            "title": "Onboarding",
            "notification_settings": {"assignees": {"assignee_notification_cadence": "never"}},
        })
        self.assertEqual(r.status_code, 201, r.text)
        settings = r.json()["blueprint"]["notification_settings"]
        self.assertEqual(settings["assignees"], {"assignee_notification_cadence": "never",
                                                 "notify_assignee_on_create_and_delete": True})
        self.assertTrue(all(settings["flow_owners"].values()))
        bp_id = r.json()["blueprint"]["id"]
        r = self.client.patch(f"/v2/flow-blueprints/{bp_id}?apply_to_existing_flows=true", json={
            "notification_settings": {"flow_owners": {"notify_flow_owners_on_mode_change": False}},
        })
        self.assertEqual(r.status_code, 200, r.text)
        settings = r.json()["blueprint"]["notification_settings"]
        self.assertFalse(settings["flow_owners"]["notify_flow_owners_on_mode_change"])
        self.assertTrue(settings["flow_owners"]["notify_flow_owners_on_hold"])  # untouched
        self.assertEqual(settings["assignees"]["assignee_notification_cadence"], "never")
        r = self.client.post("/v2/flow-blueprints", json={"title": "Other", "tasks": [
            {"key": "a", "title": "A", "notification_cadence": "never"},
        ]})
        self.assertNotIn("notification_cadence", r.json()["tasks"][0])  # no longer a task setting

    def test_flow_count_route(self):
        bp_id, _ = self._blueprint()
        self.assertEqual(self.client.get(f"/v2/flow-blueprints/{bp_id}/flow-count").json(),
                         {"success": True, "flow_blueprint_id": bp_id, "flow_count": 0})
        self._flow(bp_id)
        self._flow(bp_id, assignee_ids=[self.bob.id])
        self.assertEqual(self.client.get(f"/v2/flow-blueprints/{bp_id}/flow-count").json()["flow_count"], 2)
        r = self.client.get("/v2/flow-blueprints/999999/flow-count")
        self.assertEqual((r.status_code, r.json()["detail"]["code"]), (404, "FLOW_BLUEPRINT_NOT_FOUND"))

    def test_category_routes(self):
        bp_id, ids = self._blueprint()
        r = self.client.post("/v2/categories", json={"name": "HR", "description": "People"})
        self.assertEqual(r.status_code, 201, r.text)
        hr = r.json()["category"]["id"]
        self.assertEqual(self.client.get("/v2/categories").json()["categories"][0]["can_delete"], True)
        r = self.client.post(f"/v2/flow-blueprints/{bp_id}/categories", params=APPLY, json={"category_ids": [hr]})
        self.assertEqual(r.json()["categories"], [{"id": hr, "name": "HR"}], r.text)
        r = self.client.post(f"/v2/flow-blueprints/tasks/{ids['A']}/categories", params=APPLY,
                             json={"category_ids": [hr]})
        self.assertEqual(r.status_code, 200, r.text)
        blueprint = self.client.get("/v2/flow-blueprints").json()["blueprints"][0]
        self.assertEqual(blueprint["categories"], [{"id": hr, "name": "HR"}])
        r = self.client.delete(f"/v2/flow-blueprints/tasks/{ids['A']}/categories/{hr}", params=APPLY)
        self.assertEqual(r.json()["categories"], [], r.text)
        r = self.client.delete(f"/v2/flow-blueprints/{bp_id}/categories/{hr}", params=APPLY)
        self.assertEqual(r.json()["categories"], [], r.text)
        r = self.client.request("DELETE", "/v2/categories", json={"category_ids": [hr]})
        self.assertEqual(r.json()["deleted_ids"], [hr], r.text)


if __name__ == "__main__":
    unittest.main()
