"""personal-context resolves the caller once per request, not once per link.

Real-data test 2026-11-27: 44 widget links x ~11 queries each = ~480 queries
per request (65 s against a remote database). The user, admin decision and
RBAC closures are now resolved once; visibility per link is still checked.
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import app.routers.airtable as airtable


class PersonalContextViewerTests(unittest.TestCase):
    def run_endpoint(self, viewer):
        calls = {"viewer": 0, "visible": []}

        def resolve(_db, _email):
            calls["viewer"] += 1
            return viewer

        def visible(_db, link, _email, *, viewer=None, bundle=None):
            calls["visible"].append((link, viewer, bundle.component_id))
            return None  # nothing visible: no Airtable call is made

        bundles = {f"link-{i}": SimpleNamespace(component_id=i, config={}, data={}, pat=None) for i in range(3)}
        with patch.object(airtable, "list_airtable_component_links", return_value=list(bundles)), \
                patch.object(airtable, "get_airtable_component_bundle", side_effect=lambda _db, link: bundles[link]), \
                patch.object(airtable, "_airtable_personal_viewer", side_effect=resolve), \
                patch.object(airtable, "_airtable_component_visible_to", side_effect=visible):
            result = asyncio.run(airtable.get_airtable_personal_context(
                identity={"email": "Member@RenPhil.org"}, db=object(), airtable_service=object(),
            ))
        return result, calls

    def test_the_viewer_is_resolved_once_and_shared_by_every_link(self):
        viewer = (SimpleNamespace(id=7), object(), False)
        _result, calls = self.run_endpoint(viewer)
        self.assertEqual(calls["viewer"], 1)
        self.assertEqual([c[0] for c in calls["visible"]], ["link-0", "link-1", "link-2"])
        self.assertTrue(all(c[1] is viewer for c in calls["visible"]))

    def test_an_unknown_identity_checks_no_link(self):
        _result, calls = self.run_endpoint(None)
        self.assertEqual(calls["viewer"], 1)
        self.assertEqual(calls["visible"], [])
