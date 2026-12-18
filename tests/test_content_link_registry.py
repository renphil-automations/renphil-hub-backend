from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg2://validation:validation@localhost/validation")
os.environ.setdefault("DATABASE_URL_V2", "postgresql+psycopg2://validation:validation@localhost/validation_v2")


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


from app.db_v2.database import BaseV2  # noqa: E402
from app.db_v2.models.component import ComponentV2  # noqa: E402
from app.db_v2.models.content_link import ComponentLinkMapV2, ContentLinkV2  # noqa: E402
from app.db_v2.models.gridstack import GridstackV2  # noqa: E402
from app.db_v2.models.nav_tab import NavTabV2  # noqa: E402
from app.db_v2.models.page_content import PageContentV2  # noqa: E402
from app.db_v2.models.tab import TabV2  # noqa: E402
from app.services.content_link_registry import (  # noqa: E402
    _normalized_url,
    canonical_registry_key,
    mark_component_links_deleted,
    mark_components_acl_refresh,
    sync_component_links,
)


class ContentLinkRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        BaseV2.metadata.create_all(engine)
        self.db = sessionmaker(bind=engine)()
        tab = TabV2(document_id="tab", title="Tab", order=0, access_control={}, locked=False, locked_by="")
        self.db.add(tab); self.db.flush()
        grid = GridstackV2(document_id="tab", name="Tab", settings={}, position=0, parent_id=None, parent_tab_id=tab.id)
        self.db.add(grid); self.db.flush()
        page = PageContentV2(content={"blocks": [{"href": "https://docs.google.com/document/d/abc/edit#heading"}, {"nested": "https://example.org/guide.pdf"}]})
        self.db.add(page); self.db.flush()
        self.component = ComponentV2(link="component", type="block_note", title="Guide", description="https://example.org/guide.pdf", props={}, access_control={}, gridstack_id=grid.id, page_content_id=page.id)
        self.db.add(self.component); self.db.flush()

    def tearDown(self) -> None:
        self.db.close()

    def test_sync_deduplicates_nested_links_and_soft_deletes_removed_component(self) -> None:
        self.assertEqual(sync_component_links(self.db, self.component), 2)
        self.db.flush()
        rows = self.db.query(ContentLinkV2).order_by(ContentLinkV2.normalized_url).all()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].normalized_url, "https://docs.google.com/document/d/abc/edit")
        self.assertTrue(all(row.resource_type == "Pending detection" for row in rows))
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 2)
        self.assertEqual(mark_component_links_deleted(self.db, self.component.id), 2)
        self.db.flush()
        self.db.expire_all()
        rows = self.db.query(ContentLinkV2).all()
        self.assertTrue(all(row.deleted for row in rows))

    def test_shared_link_is_retained_until_its_last_component_is_deleted(self) -> None:
        second_page = PageContentV2(content={"href": "https://example.org/guide.pdf#download"})
        self.db.add(second_page)
        self.db.flush()
        second_component = ComponentV2(
            link="component-two",
            type="block_note",
            title="Second guide",
            description="",
            props={},
            access_control={},
            gridstack_id=self.component.gridstack_id,
            page_content_id=second_page.id,
        )
        self.db.add(second_component)
        self.db.flush()

        self.assertEqual(sync_component_links(self.db, self.component), 2)
        self.assertEqual(sync_component_links(self.db, second_component), 1)
        self.assertEqual(self.db.query(ContentLinkV2).count(), 2)
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 3)

        self.assertEqual(mark_component_links_deleted(self.db, self.component.id), 2)
        self.db.flush()
        self.db.expire_all()
        shared_link = self.db.query(ContentLinkV2).filter_by(normalized_url="https://example.org/guide.pdf").one()
        self.assertFalse(shared_link.deleted)
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 1)

        self.assertEqual(mark_component_links_deleted(self.db, second_component.id), 1)
        self.db.flush()
        self.db.expire_all()
        self.assertTrue(self.db.query(ContentLinkV2).filter_by(id=shared_link.id).one().deleted)

    def test_ignores_only_configured_hub_hosts(self) -> None:
        self.component.description = (
            "https://hub.example/dashboard/finance "
            "https://external.example/reference.pdf"
        )

        with patch(
            "app.services.content_link_registry._internal_hosts",
            return_value={"hub.example"},
        ):
            self.assertEqual(sync_component_links(self.db, self.component), 3)

        urls = {
            row.normalized_url for row in self.db.query(ContentLinkV2).all()
        }
        self.assertNotIn("https://hub.example/dashboard/finance", urls)
        self.assertIn("https://external.example/reference.pdf", urls)

    def test_component_sync_preserves_worker_detection(self) -> None:
        sync_component_links(self.db, self.component)
        self.db.flush()
        link = (
            self.db.query(ContentLinkV2)
            .filter_by(normalized_url="https://example.org/guide.pdf")
            .one()
        )
        link.provider = "Google Drive"
        link.resource_type = "PDF"
        self.db.flush()

        self.component.description = "https://example.org/guide.pdf#updated"
        sync_component_links(self.db, self.component)
        self.db.flush()
        self.db.expire_all()

        persisted = self.db.query(ContentLinkV2).filter_by(id=link.id).one()
        self.assertEqual(persisted.provider, "Google Drive")
        self.assertEqual(persisted.resource_type, "PDF")

    def test_airtable_backed_component_urls_are_not_registered(self) -> None:
        self.component.type = "airtable_metric"
        self.component.props = {"sourceUrl": "https://airtable.com/appExample"}

        self.assertEqual(sync_component_links(self.db, self.component), 0)
        self.db.flush()
        self.assertEqual(self.db.query(ContentLinkV2).count(), 0)
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 0)

    def test_converting_a_registered_component_to_a_chart_removes_its_maps(self) -> None:
        self.assertEqual(sync_component_links(self.db, self.component), 2)
        self.db.flush()

        self.component.type = "chart"
        self.assertEqual(sync_component_links(self.db, self.component), 0)
        self.db.flush()
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 0)
        self.assertTrue(all(link.deleted for link in self.db.query(ContentLinkV2).all()))

    def test_acl_refresh_marks_only_active_links_for_affected_components(self) -> None:
        sync_component_links(self.db, self.component)
        self.db.flush()
        links = self.db.query(ContentLinkV2).all()
        for link in links:
            link.acl_refresh_required = False
        self.db.flush()

        self.assertEqual(mark_components_acl_refresh(self.db, [self.component.id]), 2)
        self.db.flush()
        self.db.expire_all()
        self.assertTrue(all(link.acl_refresh_required for link in self.db.query(ContentLinkV2).all()))

        mark_component_links_deleted(self.db, self.component.id)
        self.db.flush()
        self.assertEqual(mark_components_acl_refresh(self.db, [self.component.id]), 0)

    def test_form_embed_configuration_is_excluded_and_old_maps_are_removed(self) -> None:
        self.component.description = "Read https://example.org/guide.pdf"
        self.component.props = {"embedUrl": "https://forms.example/embed"}
        page = self.db.get(PageContentV2, self.component.page_content_id)
        page.content = {"pending": {"embedUrl": "https://forms.example/pending"}}
        sync_component_links(self.db, self.component)
        self.db.flush()

        self.component.type = "form"
        self.assertEqual(sync_component_links(self.db, self.component), 1)
        self.db.flush()
        active = self.db.query(ContentLinkV2).filter_by(deleted=False).all()
        self.assertEqual([row.normalized_url for row in active], ["https://example.org/guide.pdf"])
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 1)

    def test_canvas_widget_links_follow_add_edit_and_remove(self) -> None:
        for widget_type in (
            "block_note", "super_block_note", "markdown", "banner", "links",
            "button", "booking", "calendar", "html", "resource_carousel",
            "detail_cards", "quick_actions", "thread",
        ):
            with self.subTest(widget_type=widget_type):
                self.component.type = widget_type
                self.component.description = ""
                page = self.db.get(PageContentV2, self.component.page_content_id)
                self.component.props = {}
                page.content = {"nested": [{"url": "https://example.org/first.pdf"}]}
                self.assertEqual(sync_component_links(self.db, self.component), 1)
                page.content = {"nested": [{"url": "https://example.org/second.pdf"}]}
                self.assertEqual(sync_component_links(self.db, self.component), 1)
                self.db.flush()
                self.assertTrue(self.db.query(ContentLinkV2).filter_by(normalized_url="https://example.org/first.pdf").one().deleted)
                page.content = {}
                self.assertEqual(sync_component_links(self.db, self.component), 0)
                self.db.flush()
                self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 0)

    def test_title_links_are_captured_and_invalid_ports_do_not_break_saves(self) -> None:
        self.component.title = "Read https://example.org/title.pdf"
        self.component.description = "https://example.org:invalid/bad.pdf"
        self.component.props = {}
        self.db.get(PageContentV2, self.component.page_content_id).content = {}
        self.assertEqual(sync_component_links(self.db, self.component), 1)
        self.assertEqual(
            self.db.query(ContentLinkV2).one().normalized_url,
            "https://example.org/title.pdf",
        )


FILE_ID = "1AbC-dEf_GhIjKlMnOp"
FOLDER_ID = "0BxYz_Folder-12345"


class GoogleUrlCanonicalizationTests(unittest.TestCase):
    def test_drive_file_spellings_share_one_key(self) -> None:
        expected = f"https://drive.google.com/file/d/{FILE_ID}/view"
        for url in (
            f"https://drive.google.com/file/d/{FILE_ID}/view",
            f"https://drive.google.com/file/d/{FILE_ID}/edit",
            f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
            f"https://drive.google.com/file/d/{FILE_ID}/view?usp=drive_link",
            f"https://drive.google.com/file/d/{FILE_ID}/preview",
            f"https://drive.google.com/file/d/{FILE_ID}",
            f"https://drive.google.com/file/d/{FILE_ID}/view#heading",
            f"https://drive.google.com/open?id={FILE_ID}",
            f"https://drive.google.com/uc?id={FILE_ID}&export=download",
            f"https://drive.google.com/uc?export=download&id={FILE_ID}",
            f"https://drive.google.com/u/0/file/d/{FILE_ID}/view?usp=sharing",
            f"https://drive.google.com/file/u/0/d/{FILE_ID}/view",
            f"https://drive.google.com/u/0/open?id={FILE_ID}",
            f"https://www.drive.google.com/file/d/{FILE_ID}/view",
            f"http://DRIVE.google.com/file/d/{FILE_ID}/view",
        ):
            with self.subTest(url=url):
                self.assertEqual(_normalized_url(url), expected)

    def test_docs_sheets_and_slides_keep_their_kind(self) -> None:
        for kind in ("document", "spreadsheets", "presentation"):
            expected = f"https://docs.google.com/{kind}/d/{FILE_ID}/edit"
            for url in (
                f"https://docs.google.com/{kind}/d/{FILE_ID}/edit",
                f"https://docs.google.com/{kind}/d/{FILE_ID}/edit?usp=sharing",
                f"https://docs.google.com/{kind}/d/{FILE_ID}/edit#heading=h.abc123",
                f"https://docs.google.com/{kind}/d/{FILE_ID}/edit#gid=0",
                f"https://docs.google.com/{kind}/d/{FILE_ID}/view",
                f"https://docs.google.com/{kind}/d/{FILE_ID}/preview",
                f"https://docs.google.com/{kind}/d/{FILE_ID}",
                f"https://docs.google.com/{kind}/u/1/d/{FILE_ID}/edit",
                f"https://docs.google.com/u/1/{kind}/d/{FILE_ID}/edit?usp=drive_link",
            ):
                with self.subTest(url=url):
                    self.assertEqual(_normalized_url(url), expected)
        # Same ID, different host/kind: deliberately not merged (see report).
        self.assertNotEqual(
            _normalized_url(f"https://docs.google.com/document/d/{FILE_ID}/edit"),
            _normalized_url(f"https://drive.google.com/file/d/{FILE_ID}/view"),
        )
        self.assertNotEqual(
            _normalized_url(f"https://docs.google.com/document/d/{FILE_ID}/edit"),
            _normalized_url(f"https://docs.google.com/spreadsheets/d/{FILE_ID}/edit"),
        )

    def test_drive_folder_spellings_share_one_key(self) -> None:
        expected = f"https://drive.google.com/drive/folders/{FOLDER_ID}"
        for url in (
            f"https://drive.google.com/drive/folders/{FOLDER_ID}",
            f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=sharing",
            f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=drive_link",
            f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
            f"https://drive.google.com/drive/u/2/folders/{FOLDER_ID}?usp=sharing",
            f"https://drive.google.com/u/0/drive/folders/{FOLDER_ID}",
            f"https://www.drive.google.com/drive/folders/{FOLDER_ID}/",
        ):
            with self.subTest(url=url):
                self.assertEqual(_normalized_url(url), expected)

    def test_non_google_and_unrecognised_google_urls_keep_current_behaviour(self) -> None:
        cases = {
            "https://Example.org/Guide.pdf?b=2&a=1#frag": "https://example.org/Guide.pdf?b=2&a=1",
            "HTTP://example.org": "http://example.org/",
            "https://example.org:8443/file/d/abc/view": "https://example.org:8443/file/d/abc/view",
            "https://example.org/file/d/1AbC-dEf_GhIjKlMnOp/edit?usp=sharing": "https://example.org/file/d/1AbC-dEf_GhIjKlMnOp/edit?usp=sharing",
            # Short IDs are not Google IDs; published docs ("d/e/...") stay as authored.
            "https://docs.google.com/document/d/abc/edit#heading": "https://docs.google.com/document/d/abc/edit",
            "https://docs.google.com/document/d/e/2PACX-1vLong_Published-Id/pub?embedded=true": "https://docs.google.com/document/d/e/2PACX-1vLong_Published-Id/pub?embedded=true",
            "https://docs.google.com/forms/d/1AbC-dEf_GhIjKlMnOp/viewform?usp=sf_link": "https://docs.google.com/forms/d/1AbC-dEf_GhIjKlMnOp/viewform?usp=sf_link",
            "https://drive.google.com/drive/my-drive": "https://drive.google.com/drive/my-drive",
            "https://drive.google.com/open?id=short": "https://drive.google.com/open?id=short",
            "https://drive.google.com:443/file/d/1AbC-dEf_GhIjKlMnOp/view": "https://drive.google.com:443/file/d/1AbC-dEf_GhIjKlMnOp/view",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(_normalized_url(url), expected)
        self.assertIsNone(_normalized_url("ftp://drive.google.com/file/d/1AbC-dEf_GhIjKlMnOp/view"))
        self.assertIsNone(_normalized_url("https://example.org:invalid/bad.pdf"))

    def test_folder_child_keys_are_unchanged_and_never_canonicalised(self) -> None:
        child_key = f"https://drive.google.com/file/d/{FILE_ID}/view#hub-folder-42"
        # An authored link still drops the fragment, exactly as before.
        self.assertEqual(_normalized_url(child_key), f"https://drive.google.com/file/d/{FILE_ID}/view")
        # A stored worker folder-child key is never folded into an authored link.
        self.assertIsNone(canonical_registry_key(child_key))
        self.assertIsNone(canonical_registry_key(f"https://drive.google.com/open?id={FILE_ID}#hub-merged-into-7"))
        self.assertEqual(
            canonical_registry_key(f"https://drive.google.com/file/d/{FILE_ID}/edit?usp=sharing"),
            f"https://drive.google.com/file/d/{FILE_ID}/view",
        )


class GoogleUrlRegistrySyncTests(unittest.TestCase):
    """Registration reuses rows stored under an older spelling of one file."""

    setUp = ContentLinkRegistryTests.setUp
    tearDown = ContentLinkRegistryTests.tearDown

    def _set_links(self, *urls: str) -> None:
        self.component.description = ""
        self.component.props = {}
        self.db.get(PageContentV2, self.component.page_content_id).content = {"links": list(urls)}

    def _row(self, normalized_url: str, **values) -> ContentLinkV2:
        row = ContentLinkV2(normalized_url=normalized_url, url=normalized_url, provider="Google Drive",
                            resource_type="application/pdf", created_at=datetime.now(timezone.utc),
                            updated_at=datetime.now(timezone.utc), **values)
        self.db.add(row)
        self.db.flush()
        return row

    def test_spellings_in_one_component_register_one_row(self) -> None:
        self._set_links(
            f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
            f"https://drive.google.com/open?id={FILE_ID}",
            f"https://drive.google.com/u/0/file/d/{FILE_ID}/edit",
        )
        self.assertEqual(sync_component_links(self.db, self.component), 1)
        self.db.flush()
        row = self.db.query(ContentLinkV2).one()
        self.assertEqual(row.normalized_url, f"https://drive.google.com/file/d/{FILE_ID}/view")

    def test_other_component_spelling_reuses_the_reviewed_row(self) -> None:
        legacy = self._row(f"https://drive.google.com/open?id={FILE_ID}", ingestion_enabled=True,
                           reviewed_at=datetime.now(timezone.utc), ingested=True)
        self._set_links(f"https://drive.google.com/file/d/{FILE_ID}/view?usp=drive_link")
        self.assertEqual(sync_component_links(self.db, self.component), 1)
        self.db.flush()
        self.assertEqual(self.db.query(ContentLinkV2).count(), 1)
        self.assertEqual(self.db.query(ComponentLinkMapV2).one().link_id, legacy.id)
        self.assertTrue(legacy.ingestion_enabled and legacy.ingested)

    def test_a_folder_child_row_is_never_reused_for_a_direct_link(self) -> None:
        child = self._row(f"https://drive.google.com/file/d/{FILE_ID}/view#hub-folder-99")
        self._set_links(f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing")
        sync_component_links(self.db, self.component)
        self.db.flush()
        direct = self.db.query(ContentLinkV2).filter(ContentLinkV2.id != child.id).one()
        self.assertEqual(direct.normalized_url, f"https://drive.google.com/file/d/{FILE_ID}/view")
        self.assertEqual(self.db.query(ComponentLinkMapV2).one().link_id, direct.id)
        self.assertFalse(child.deleted)

    def test_mapped_legacy_row_is_kept_and_removed_when_the_link_is_removed(self) -> None:
        legacy = self._row(f"https://drive.google.com/file/d/{FILE_ID}/edit", ingestion_enabled=True,
                           reviewed_at=datetime.now(timezone.utc))
        self.db.add(ComponentLinkMapV2(component_id=self.component.id, link_id=legacy.id))
        self.db.flush()
        self._set_links(f"https://drive.google.com/file/d/{FILE_ID}/view")
        self.assertEqual(sync_component_links(self.db, self.component), 1)
        self.db.flush()
        self.assertEqual(self.db.query(ContentLinkV2).count(), 1)
        self.assertFalse(legacy.deleted)
        self._set_links()
        self.assertEqual(sync_component_links(self.db, self.component), 0)
        self.db.flush()
        self.assertTrue(legacy.deleted)
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 0)

    def test_two_mapped_legacy_duplicates_are_left_for_the_merge_script(self) -> None:
        first = self._row(f"https://drive.google.com/file/d/{FILE_ID}/edit")
        second = self._row(f"https://drive.google.com/open?id={FILE_ID}")
        for row in (first, second):
            self.db.add(ComponentLinkMapV2(component_id=self.component.id, link_id=row.id))
        self.db.flush()
        self._set_links(f"https://drive.google.com/file/d/{FILE_ID}/view")
        sync_component_links(self.db, self.component)
        self.db.flush()
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 2)
        self.assertFalse(first.deleted or second.deleted)
        self._set_links()
        sync_component_links(self.db, self.component)
        self.db.flush()
        self.assertTrue(first.deleted and second.deleted)
        self.assertEqual(self.db.query(ComponentLinkMapV2).count(), 0)
