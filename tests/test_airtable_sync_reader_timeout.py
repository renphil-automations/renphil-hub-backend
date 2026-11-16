"""The sync reader really uses its request timeout.

pyairtable 3.4.0 stores `Api(timeout=...)` but never passes it to `requests`,
so before `airtable_reader._with_timeout` a stalled Airtable could hang a sync
run's thread (or the mappings endpoint) for good.

Airtable is never called: the HTTP adapter is patched and records the timeout
each request was sent with.
"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

import requests
from pyairtable import Api
from requests.adapters import HTTPAdapter

from app.services.airtable_sync import airtable_reader as reader
from app.services.airtable_sync.airtable_reader import PyairtableSource, SyncConfig

TOKEN = "patSECRETTOKEN1234.abcdefabcdef"
BASE = "appHUBBASE000000a"
TABLE = "tblProgramRoles00"
SCHEMA = {
    "tables": [
        {
            "id": TABLE,
            "name": "Program Roles",
            "primaryFieldId": "fldName0000000001",
            "fields": [
                {"id": "fldName0000000001", "name": "Name", "type": "singleLineText"},
                {
                    "id": "fldDesignation001",
                    "name": "Designation",
                    "type": "singleSelect",
                    "options": {
                        "choices": [
                            {"id": "selA", "name": "Program Lead", "color": "blueLight2"},
                            {"id": "selB", "name": "Member", "color": "greenLight2"},
                        ]
                    },
                },
            ],
            "views": [],
        }
    ]
}


def _response(request, body) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    response.request = request
    response.url = request.url
    return response


class HttpFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.sent: list[tuple[str, str, object]] = []  # (method, url, timeout)

        def fake_send(adapter, request, **kwargs):
            self.sent.append((request.method, request.url, kwargs.get("timeout")))
            return _response(request, SCHEMA if "/meta/" in request.url else {"records": []})

        patcher = mock.patch.object(HTTPAdapter, "send", autospec=True, side_effect=fake_send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def timeouts(self) -> set:
        return {timeout for _method, _url, timeout in self.sent}


class LibraryBehaviourTests(HttpFixture):
    def test_pyairtable_alone_sends_no_timeout(self) -> None:
        """The reason for the fix. If this fails after a pyairtable upgrade,
        the library applies the timeout itself and `_with_timeout` can go."""
        Api(TOKEN, timeout=(10, 60), retry_strategy=None).table(BASE, TABLE).all()
        self.assertTrue(self.sent)
        self.assertEqual(self.timeouts(), {None})


class ReaderTimeoutTests(HttpFixture):
    def source(self) -> PyairtableSource:
        return PyairtableSource(SyncConfig(base_id=BASE, api_key=TOKEN, tables=()))

    def test_the_timeout_value(self) -> None:
        self.assertEqual(reader._REQUEST_TIMEOUT, (10, 60))

    def test_reading_records_uses_the_timeout(self) -> None:
        self.assertEqual(self.source().records(TABLE, ["Name"]), [])
        self.assertTrue(self.sent)
        self.assertEqual(self.timeouts(), {reader._REQUEST_TIMEOUT})

    def test_reading_the_schema_uses_the_timeout(self) -> None:
        self.assertEqual(self.source().field_names(TABLE), {"Name", "Designation"})
        self.assertEqual(self.timeouts(), {reader._REQUEST_TIMEOUT})

    def test_designation_choices_uses_the_timeout(self) -> None:
        settings = SimpleNamespace(
            RENPHIL_HUB_BASE_ID=BASE,
            AIRTABLE_SYNC_PROGRAM_ROLES_TABLE=TABLE,
            AIRTABLE_SYNC_PROGRAM_ROLES_DESIGNATION_FIELD="Designation",
            AIRTABLE_API_KEY=TOKEN,
        )
        with mock.patch.object(reader, "get_settings", return_value=settings):
            self.assertEqual(reader.designation_choices(), ["Program Lead", "Member"])
        self.assertTrue(self.sent)
        self.assertEqual(self.timeouts(), {reader._REQUEST_TIMEOUT})

    def test_an_explicit_timeout_still_wins(self) -> None:
        api = reader._with_timeout(Api(TOKEN, retry_strategy=None))
        api.session.request("GET", f"https://api.airtable.com/v0/{BASE}/{TABLE}", timeout=(1, 2))
        self.assertEqual(self.timeouts(), {(1, 2)})

    def test_the_token_still_travels_in_the_header_only(self) -> None:
        self.source().records(TABLE, ["Name"])
        for _method, url, _timeout in self.sent:
            self.assertNotIn(TOKEN, url)


if __name__ == "__main__":
    unittest.main()
