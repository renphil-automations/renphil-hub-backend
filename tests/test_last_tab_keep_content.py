"""Keep content when deleting the last sub-tab or the last tab variant
(plan_last_tab_keep_content_2026-12-18.md).

`DELETE /v2/tabs/{document_id}?keep_content=true` moves the tab's top-level
widgets (and their Super Block Note descendants) to the parent canvas and
deletes only the emptied tab. Same in-memory-SQLite fixture as
tests/test_tab_locking.py, including the `finally: db.close()` dependency
override, so nothing here touches a real database.
"""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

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
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-keep-content-tests-only")
os.environ.setdefault("JWT_ALGORITHM", "HS256")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2, get_db_v2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.gridstack import GridstackV2  # noqa: E402
from app.db_v2.models.hub import HubV2  # noqa: E402
from app.db_v2.models.nav_tab import NavTabV2  # noqa: E402
from app.db_v2.models.page_content import PageContentV2  # noqa: E402
from app.db_v2.models.resource_grant import NODE_COLUMNS, ResourceGrantV2  # noqa: E402
from app.db_v2.models.tab import TabV2  # noqa: E402
from app.db_v2.models.user import UserV2  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import gridstack_service  # noqa: E402
from app.services.access_visibility_service import resolve_gridstack_node  # noqa: E402
from app.services.gridstack_service import (  # noqa: E402
    GRIDSTACK_REPRESENTATION_TYPES,
    create_tab_v2,
    create_tab_variant_v2,
    delete_tab_subtree_by_document_id_v2,
    get_gridstack_by_document_id,
)
from app.services.super_blocknote_service import SBN_ROOT_TYPE, create_sbn_node  # noqa: E402


class KeepContentFixture(unittest.TestCase):
    """hub -> nav -> root tab -> (variants) -> (sub-grids), all built through
    the real service functions; widgets are written directly."""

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

        app = create_app()

        def _override_db():
            db = self._session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db_v2] = _override_db
        self.client = TestClient(app, raise_server_exceptions=False)

        self.hub = HubV2(document_id="hub-1")
        self.db.add(self.hub)
        self.nav = NavTabV2(document_id="nav-1", slug="nav-1", title="Nav 1", protected=False)
        self.db.add(self.nav)
        self.db.commit()

        root = create_tab_v2(self.db, title="Root", nav_tab_id=self.nav.id)
        self.root_doc = root["documentId"]

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    # -- builders -----------------------------------------------------------

    def _variant(self, title: str) -> str:
        return create_tab_variant_v2(self.db, parent_document_id=self.root_doc, title=title)["documentId"]

    def _sub(self, parent_doc: str, title: str) -> str:
        return create_tab_v2(self.db, title=title, parent_document_id=parent_doc)["documentId"]

    def _gs(self, doc: str) -> GridstackV2 | None:
        self.db.expire_all()
        return get_gridstack_by_document_id(self.db, doc)

    def _widget(self, doc: str, link: str, *, x=0, y=0, w=4, h=3, text="hello") -> ComponentV2:
        page_content = PageContentV2(content=[{"type": "paragraph", "content": text}])
        self.db.add(page_content)
        self.db.flush()
        component = ComponentV2(
            link=link,
            title=link,
            type="markdown",
            x=x,
            y=y,
            width=w,
            height=h,
            props={"p": link},
            access_control={"roles": ["x"]},
            gridstack_id=self._gs(doc).id,
            page_content_id=page_content.id,
        )
        self.db.add(component)
        self.db.commit()
        return component

    def _sbn_with_leaf(self, doc: str, link: str) -> tuple[ComponentV2, ComponentV2]:
        root = ComponentV2(
            link=link, title=link, type=SBN_ROOT_TYPE, x=4, y=0, width=4, height=4,
            gridstack_id=self._gs(doc).id,
        )
        self.db.add(root)
        self.db.commit()
        create_sbn_node(self.db, link, "Leaf", content=[{"type": "paragraph"}])
        leaf = self.db.query(ComponentV2).filter(ComponentV2.super_blocknote_id == root.id).one()
        return root, leaf

    def _snapshot(self, component_id: int) -> dict:
        self.db.expire_all()
        c = self.db.query(ComponentV2).filter(ComponentV2.id == component_id).one()
        return {
            "link": c.link, "x": c.x, "y": c.y, "w": c.width, "h": c.height, "props": c.props,
            "access_control": c.access_control, "page_content_id": c.page_content_id,
            "gridstack_id": c.gridstack_id, "super_blocknote_id": c.super_blocknote_id,
        }

    def _representation_ids(self, gridstack_id: int) -> list[int]:
        return [
            row[0]
            for row in self.db.query(ComponentV2.id).filter(
                ComponentV2.gridstack_id == gridstack_id,
                ComponentV2.type.in_(GRIDSTACK_REPRESENTATION_TYPES),
            )
        ]

    def _keep(self, doc: str) -> dict:
        return delete_tab_subtree_by_document_id_v2(self.db, doc, keep_content=True)


# ---------------------------------------------------------------------------
# The move itself (service level)
# ---------------------------------------------------------------------------


class TestKeepContentMove(KeepContentFixture):
    def test_last_sub_grid_moves_widgets_and_sbn_children_to_its_variant(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        variant_gs_id = self._gs(variant_doc).id
        sub_gs_id = self._gs(sub_doc).id
        rep_ids = self._representation_ids(sub_gs_id)
        self.assertTrue(rep_ids)

        w1 = self._widget(sub_doc, "w1", x=2, y=5, w=3, h=2)
        sbn_root, leaf = self._sbn_with_leaf(sub_doc, "sbn1")
        before = {cid: self._snapshot(cid) for cid in (w1.id, sbn_root.id, leaf.id)}
        page_text_before = self.db.query(PageContentV2).filter(
            PageContentV2.id == before[w1.id]["page_content_id"]
        ).one().content

        result = self._keep(sub_doc)

        # The tab is gone, along with its representation row.
        self.assertIsNone(self._gs(sub_doc))
        self.assertEqual(
            self.db.query(ComponentV2).filter(ComponentV2.id.in_(rep_ids)).count(), 0
        )
        # Widgets kept their id, link, layout, props, AC and page content.
        for cid, snap in before.items():
            after = self._snapshot(cid)
            self.assertEqual(after["gridstack_id"], variant_gs_id)
            for key in ("link", "x", "y", "w", "h", "props", "access_control",
                        "page_content_id", "super_blocknote_id"):
                self.assertEqual(after[key], snap[key], key)
        self.assertEqual(
            self.db.query(PageContentV2).filter(
                PageContentV2.id == before[w1.id]["page_content_id"]
            ).one().content,
            page_text_before,
        )
        # Response.
        self.assertEqual(result["moved_to"], variant_doc)
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(result["deleted_tabs"][0]["documentId"], sub_doc)
        self.assertEqual(result["parent_content"]["documentId"], variant_doc)
        self.assertCountEqual(
            result["parent_content"]["content"]["widgets"].keys(), [str(w1.id), str(sbn_root.id)]
        )
        self.assertCountEqual(
            result["search_updates"],
            [{"component_id": rid, "action": "delete"} for rid in rep_ids]
            + [{"component_id": cid, "action": "upsert"} for cid in (w1.id, sbn_root.id, leaf.id)],
        )

    def test_last_variant_moves_widgets_to_the_root_and_deletes_the_variant_tab(self) -> None:
        variant_doc = self._variant("V1")
        variant_tab_id = self._gs(variant_doc).parent_tab_id
        root_gs_id = self._gs(self.root_doc).id
        w1 = self._widget(variant_doc, "w1", y=1)
        sbn_root, leaf = self._sbn_with_leaf(variant_doc, "sbn1")

        result = self._keep(variant_doc)

        self.assertIsNone(self._gs(variant_doc))
        self.assertIsNone(self.db.query(TabV2).filter(TabV2.id == variant_tab_id).first())
        for cid in (w1.id, sbn_root.id, leaf.id):
            self.assertEqual(self._snapshot(cid)["gridstack_id"], root_gs_id)
        self.assertEqual(self._snapshot(w1.id)["y"], 1)
        self.assertEqual(result["moved_to"], self.root_doc)
        self.assertCountEqual(
            result["parent_content"]["content"]["widgets"].keys(), [str(w1.id), str(sbn_root.id)]
        )
        # The root is a plain tab again.
        root_tab_id = self._gs(self.root_doc).parent_tab_id
        self.assertEqual(self.db.query(TabV2).filter(TabV2.parent_tab_id == root_tab_id).count(), 0)

    def test_widget_grants_and_locks_survive_and_the_deleted_tabs_grant_goes(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        w1 = self._widget(sub_doc, "w1")
        sub_node = resolve_gridstack_node(self.db, self._gs(sub_doc))
        user = UserV2(email="u@renphil.org", has_signed_in=True, created_at=datetime.now(timezone.utc))
        self.db.add(user)
        self.db.flush()
        for node in (("component", w1.id), sub_node):
            self.db.add(ResourceGrantV2(
                **{NODE_COLUMNS[node[0]]: node[1]}, user_id=user.id, level="view",
                created_at=datetime.now(timezone.utc),
            ))
        w1.locked, w1.locked_by, w1.locked_at = True, "someone@renphil.org", datetime.now(timezone.utc)
        self.db.commit()

        self._keep(sub_doc)

        self.db.expire_all()
        grants = self.db.query(ResourceGrantV2).filter(ResourceGrantV2.user_id == user.id).all()
        self.assertEqual([g.component_id for g in grants], [w1.id])
        moved = self.db.query(ComponentV2).filter(ComponentV2.id == w1.id).one()
        self.assertTrue(moved.locked)
        self.assertEqual(moved.locked_by, "someone@renphil.org")

    def test_widgets_are_shifted_below_what_the_parent_already_holds(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        existing = self._widget(variant_doc, "on-parent", y=2, h=4)
        moved = self._widget(sub_doc, "moved", y=1, h=2)

        self._keep(sub_doc)

        self.assertEqual(self._snapshot(existing.id)["y"], 2)
        self.assertEqual(self._snapshot(moved.id)["y"], 7)  # 1 + (2 + 4)

    def test_empty_last_sub_grid_is_simply_deleted(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        result = self._keep(sub_doc)
        self.assertIsNone(self._gs(sub_doc))
        self.assertEqual(result["parent_content"]["content"]["widgets"], {})
        self.assertTrue(all(u["action"] == "delete" for u in result["search_updates"]))

    def test_default_delete_is_unchanged_and_destroys_the_widgets(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        w1 = self._widget(sub_doc, "w1")
        page_content_id = w1.page_content_id

        result = delete_tab_subtree_by_document_id_v2(self.db, sub_doc)

        self.assertIsNone(self._gs(sub_doc))
        self.assertIsNone(self.db.query(ComponentV2).filter(ComponentV2.id == w1.id).first())
        self.assertIsNone(
            self.db.query(PageContentV2).filter(PageContentV2.id == page_content_id).first()
        )
        self.assertNotIn("moved_to", result)
        self.assertNotIn("parent_content", result)
        self.assertEqual(result["message"], "Tab subtree deleted successfully")


# ---------------------------------------------------------------------------
# Eligibility refusals (service level) — nothing may change
# ---------------------------------------------------------------------------


class TestKeepContentRefusals(KeepContentFixture):
    def _assert_refused_untouched(self, doc: str, widget: ComponentV2, message_part: str) -> None:
        gs_id = self._gs(doc).id
        with self.assertRaises(ValueError) as ctx:
            self._keep(doc)
        self.assertIn(message_part, str(ctx.exception))
        self.assertIsNotNone(self._gs(doc))
        self.assertEqual(self._snapshot(widget.id)["gridstack_id"], gs_id)

    def test_not_the_last_sub_grid(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        self._sub(variant_doc, "S2")
        w = self._widget(sub_doc, "w")
        self._assert_refused_untouched(sub_doc, w, "last sub-tab")

    def test_sub_grid_with_its_own_sub_grids(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        self._sub(sub_doc, "S1a")
        w = self._widget(sub_doc, "w")
        self._assert_refused_untouched(sub_doc, w, "no sub-tabs of its own")

    def test_not_the_last_variant(self) -> None:
        v1 = self._variant("V1")
        self._variant("V2")
        w = self._widget(v1, "w")
        self._assert_refused_untouched(v1, w, "last tab variant")

    def test_variant_with_a_sub_grid(self) -> None:
        v1 = self._variant("V1")
        self._sub(v1, "S1")
        w = self._widget(v1, "w")
        self._assert_refused_untouched(v1, w, "has no sub-tabs")

    def test_root_tab(self) -> None:
        w = self._widget(self.root_doc, "w")
        self._assert_refused_untouched(self.root_doc, w, "sub-tab or a tab variant")


# ---------------------------------------------------------------------------
# Rollback (service level): a failure after the move leaves nothing moved
# ---------------------------------------------------------------------------


class TestKeepContentRollback(KeepContentFixture):
    def test_failure_mid_way_rolls_everything_back(self) -> None:
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        sub_gs_id = self._gs(sub_doc).id
        w1 = self._widget(sub_doc, "w1")
        sbn_root, leaf = self._sbn_with_leaf(sub_doc, "sbn1")
        rep_ids = self._representation_ids(sub_gs_id)

        # Fails after the widgets moved and the tab rows were deleted
        # (flushed), before the single commit.
        with patch.object(
            gridstack_service, "mark_components_acl_refresh", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                self._keep(sub_doc)

        fresh = self._session_factory()
        try:
            self.assertIsNotNone(
                fresh.query(GridstackV2).filter(GridstackV2.id == sub_gs_id).first()
            )
            self.assertEqual(
                fresh.query(ComponentV2).filter(ComponentV2.id.in_(rep_ids)).count(), len(rep_ids)
            )
            for cid in (w1.id, sbn_root.id, leaf.id):
                row = fresh.query(ComponentV2).filter(ComponentV2.id == cid).one()
                self.assertEqual(row.gridstack_id, sub_gs_id)
        finally:
            fresh.close()

    def test_leftover_non_widget_row_refuses_instead_of_deleting(self) -> None:
        """A row on the tab that is neither a top-level widget nor the
        representation (here: an SBN child whose root lives elsewhere) must
        stop the delete, not be destroyed with it."""
        variant_doc = self._variant("V1")
        sub_doc = self._sub(variant_doc, "S1")
        sub_gs_id = self._gs(sub_doc).id
        sbn_root, _leaf = self._sbn_with_leaf(variant_doc, "sbn-elsewhere")
        stray = ComponentV2(
            link="stray", title="stray", type="block_note", gridstack_id=sub_gs_id,
            super_blocknote_id=sbn_root.id,
        )
        self.db.add(stray)
        self.db.commit()
        w = self._widget(sub_doc, "w")

        with self.assertRaises(ValueError):
            self._keep(sub_doc)

        self.assertIsNotNone(self._gs(sub_doc))
        self.assertEqual(self._snapshot(w.id)["gridstack_id"], sub_gs_id)
        self.assertEqual(self._snapshot(stray.id)["gridstack_id"], sub_gs_id)


# ---------------------------------------------------------------------------
# Through the router: query param, access and session gates, wire shape
# ---------------------------------------------------------------------------


class TestKeepContentRouter(KeepContentFixture):
    def setUp(self) -> None:
        super().setUp()
        self.variant_doc = self._variant("V1")
        self.sub_doc = self._sub(self.variant_doc, "S1")
        self.w1 = self._widget(self.sub_doc, "w1")
        root_tab_id = self._gs(self.root_doc).parent_tab_id

        now = datetime.now(timezone.utc)
        self.editor = UserV2(email="editor@renphil.org", has_signed_in=True, created_at=now)
        self.viewer = UserV2(email="viewer@renphil.org", has_signed_in=True, created_at=now)
        self.other_editor = UserV2(email="other@renphil.org", has_signed_in=True, created_at=now)
        self.db.add_all([self.editor, self.viewer, self.other_editor])
        self.db.flush()
        for user, level in ((self.editor, "edit"), (self.viewer, "view"), (self.other_editor, "edit")):
            self.db.add(ResourceGrantV2(
                tab_id=root_tab_id, user_id=user.id, level=level, created_at=now,
            ))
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

    def _lock(self, doc: str, email: str) -> str:
        resp = self.client.put(f"/v2/tabs/{doc}/lock", json={}, headers=self._auth(email))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["data"]["lock_token"]

    def _delete(self, doc: str, headers: dict, keep: bool = True):
        suffix = "?keep_content=true" if keep else ""
        return self.client.delete(f"/v2/tabs/{doc}{suffix}", headers=headers)

    def _widget_location(self) -> int:
        self.db.expire_all()
        return self.db.query(ComponentV2).filter(ComponentV2.id == self.w1.id).one().gridstack_id

    def test_editor_with_a_session_on_the_parent_keeps_the_content(self) -> None:
        token = self._lock(self.variant_doc, self.editor.email)
        resp = self._delete(self.sub_doc, {**self._auth(self.editor.email), "X-Edit-Tokens": token})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["moved_to"], self.variant_doc)
        widget = data["parent_content"]["content"]["widgets"][str(self.w1.id)]
        # Built with the caller's REFRESHED access: the moved widget is shown
        # in full, not as a restricted placeholder.
        self.assertNotEqual(widget["type"], "restricted")
        self.assertEqual(widget["type"], "markdown")
        self.assertIn({"component_id": self.w1.id, "action": "upsert"}, data["search_updates"])
        self.assertEqual(self._widget_location(), self._gs(self.variant_doc).id)

    def test_matches_get_content_shape(self) -> None:
        token = self._lock(self.variant_doc, self.editor.email)
        resp = self._delete(self.sub_doc, {**self._auth(self.editor.email), "X-Edit-Tokens": token})
        content = self.client.get(
            f"/v2/tabs/{self.variant_doc}/content", headers=self._auth(self.editor.email)
        )
        self.assertEqual(content.status_code, 200, content.text)
        self.assertEqual(resp.json()["data"]["parent_content"], content.json()["data"])

    def test_view_only_caller_is_refused_and_nothing_moves(self) -> None:
        resp = self._delete(self.sub_doc, self._auth(self.viewer.email))
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(self._widget_location(), self._gs(self.sub_doc).id)

    def test_outsider_gets_404_not_an_eligibility_answer(self) -> None:
        self._sub(self.variant_doc, "S2")  # would be ineligible (400) for an editor
        resp = self._delete(self.sub_doc, self._auth("outsider@renphil.org"))
        self.assertEqual(resp.status_code, 404, resp.text)

    def test_missing_session_is_refused(self) -> None:
        resp = self._delete(self.sub_doc, self._auth(self.editor.email))
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._widget_location(), self._gs(self.sub_doc).id)

    def test_someone_elses_session_token_is_refused(self) -> None:
        other_token = self._lock(self.variant_doc, self.other_editor.email)
        resp = self._delete(
            self.sub_doc, {**self._auth(self.editor.email), "X-Edit-Tokens": other_token}
        )
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._widget_location(), self._gs(self.sub_doc).id)

    def test_not_last_is_a_400(self) -> None:
        self._sub(self.variant_doc, "S2")
        token = self._lock(self.variant_doc, self.editor.email)
        resp = self._delete(self.sub_doc, {**self._auth(self.editor.email), "X-Edit-Tokens": token})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(self._widget_location(), self._gs(self.sub_doc).id)

    def test_variant_keep_through_the_router(self) -> None:
        # Make V1 a sub-grid-free last variant: remove its sub-grid first.
        token = self._lock(self.variant_doc, self.editor.email)
        headers = {**self._auth(self.editor.email), "X-Edit-Tokens": token}
        self.assertEqual(self._delete(self.sub_doc, headers).status_code, 200)
        root_token = self._lock(self.root_doc, self.editor.email)
        resp = self._delete(
            self.variant_doc, {**self._auth(self.editor.email), "X-Edit-Tokens": root_token}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()["data"]
        self.assertEqual(data["moved_to"], self.root_doc)
        self.assertIn(str(self.w1.id), data["parent_content"]["content"]["widgets"])
        self.assertEqual(self._widget_location(), self._gs(self.root_doc).id)

    def test_default_query_param_keeps_the_old_behaviour(self) -> None:
        w1_id = self.w1.id
        token = self._lock(self.variant_doc, self.editor.email)
        resp = self._delete(
            self.sub_doc, {**self._auth(self.editor.email), "X-Edit-Tokens": token}, keep=False
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("moved_to", resp.json()["data"])
        self.db.expire_all()
        self.assertIsNone(self.db.query(ComponentV2).filter(ComponentV2.id == w1_id).first())


if __name__ == "__main__":
    unittest.main()
