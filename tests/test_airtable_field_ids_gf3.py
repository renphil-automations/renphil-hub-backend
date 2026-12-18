"""GF-3 (backend half): the `/rows/full` gate decides on the resolved
settings (plan_airtable_field_ids_gap_fixes_2026-12-04.md §5, G3.5).

The gate used to compare the STORED group against the STORED columns as raw
values, so columns saved as field IDs and a group saved as a name (or the
reverse) never matched and a valid grouping lost its headers. It now runs
after `_resolve_widget_read`, on settings where both are in one format.

Airtable is never called: FI-3's `FakeAirtable` and FI-4's router fixture.

Run with:
    PYTHONPATH=. .venv/Scripts/python.exe -m unittest tests.test_airtable_field_ids_gf3
"""

from __future__ import annotations

import unittest

from tests.test_airtable_deleted_fields import GRANTED, _RouterBase
from tests.test_airtable_field_id_reads import F_AMOUNT, F_NAME, F_STATUS

ASC = "asc"


def _group(field: str) -> dict[str, str]:
    return {"field": field, "direction": ASC}


class FullRowsGateTests(_RouterBase):
    def setUp(self) -> None:
        super().setUp()
        # A fresh cached list: the resolve reads it from the cache, no
        # Airtable call, the normal case on a warm view.
        self.cache_list()

    def full(self, link: str) -> dict:
        resp = self.get(f"{link}/rows/full")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_columns_as_ids_and_the_group_as_a_name_open_the_gate(self) -> None:
        self._widget("g3-ids-name", selectedColumns=[F_NAME, F_STATUS], defaultGroup=_group("Status"))
        body = self.full("g3-ids-name")
        self.assertTrue(body["available"], body)
        self.assertEqual(body["fields"], ["Name", "Status"])
        self.assertTrue(body["rows"], "the rows are served")

    def test_columns_as_names_and_the_group_as_an_id_open_the_gate(self) -> None:
        self._widget("g3-names-id", selectedColumns=["Name", "Status"], defaultGroup=_group(F_STATUS))
        body = self.full("g3-names-id")
        self.assertTrue(body["available"], body)
        self.assertEqual(body["fields"], ["Name", "Status"])

    def test_a_group_not_among_the_columns_is_refused_with_no_airtable_call(self) -> None:
        self._widget("g3-hidden", selectedColumns=[F_NAME, F_AMOUNT], defaultGroup=_group("Status"))
        body = self.full("g3-hidden")
        self.assertFalse(body["available"])
        self.assertEqual(body["rows"], [])
        self.assertEqual(self.airtable.schema_calls, 0, "the resolve read the cached list")
        self.assertEqual(self.airtable.calls, [], "no records read")

    def test_an_unknown_group_name_is_refused(self) -> None:
        self._widget("g3-unknown", selectedColumns=[F_NAME, F_STATUS], defaultGroup=_group("Nope"))
        body = self.full("g3-unknown")
        self.assertFalse(body["available"])
        self.assertEqual(self.airtable.calls, [])

    def test_viewer_controls_open_it_regardless_and_are_checked_first(self) -> None:
        self._widget(
            "g3-vc",
            selectedColumns=[F_NAME, F_AMOUNT],
            defaultGroup=_group("Status"),
            viewerControlsEnabled=True,
        )
        self.assertTrue(self.full("g3-vc")["available"])

    def test_a_malformed_group_is_refused(self) -> None:
        self._widget("g3-bad", selectedColumns=[F_NAME, F_STATUS], defaultGroup={"field": F_STATUS})
        self.assertFalse(self.full("g3-bad")["available"])
        self.assertEqual(self.airtable.calls, [])


class FullRowsGateNamePathTests(_RouterBase):
    """No `fieldNames` record and only names: nothing is resolved, the
    settings are the stored ones and the answer is today's."""

    def test_names_only_group_among_the_columns_opens(self) -> None:
        self._widget("g3-np-open", fieldNames=None, selectedColumns=["Name", "Status"],
                     defaultGroup=_group("Status"))
        body = self.get("g3-np-open/rows/full").json()
        self.assertTrue(body["available"], body)
        self.assertEqual(self.airtable.schema_calls, 0, "the name path reads no list")

    def test_names_only_group_not_among_the_columns_is_refused(self) -> None:
        self._widget("g3-np-shut", fieldNames=None, selectedColumns=["Name", "Amount"],
                     defaultGroup=_group("Status"))
        body = self.get("g3-np-shut/rows/full").json()
        self.assertFalse(body["available"])
        self.assertEqual(self.airtable.calls, [])
        self.assertEqual(self.airtable.schema_calls, 0)


class EditorPreviewFieldIdsTests(_RouterBase):
    """G3.1: the editor preview carries `field_ids` (current name -> ID) for
    a names-holding widget with a `fieldNames` record, flag off included, so
    edit mode keys column widths by ID like the viewer."""

    def preview(self, link: str, **body) -> dict:
        resp = self.client.post("/data/airtable/component/preview",
                                json={"link": link, **body}, headers=self._auth(GRANTED))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_names_with_a_record_get_field_ids_with_the_flag_off(self) -> None:
        self._widget("g3-pv", selectedColumns=["Name", "Status"])
        body = self.preview("g3-pv", selectedColumns=["Name", "Status"])
        self.assertFalse(body["field_ids_enabled"], "flag off: pickers save names")
        self.assertEqual(body["field_ids"], {"Name": F_NAME, "Status": F_STATUS})

    def test_the_blocked_preview_carries_them_too(self) -> None:
        self._widget("g3-pv-blocked", selectedColumns=[F_NAME, F_AMOUNT])
        self.airtable.delete(F_AMOUNT)
        body = self.preview("g3-pv-blocked", selectedColumns=[F_NAME, F_AMOUNT])
        self.assert_blocked(body)
        self.assertEqual(body["field_ids"], {"Name": F_NAME})

    def test_the_name_path_has_none(self) -> None:
        self._widget("g3-pv-names", fieldNames=None, selectedColumns=["Name", "Status"])
        body = self.preview("g3-pv-names", selectedColumns=["Name", "Status"])
        self.assertEqual(body["field_ids"], {})


if __name__ == "__main__":
    unittest.main()
