"""The ONE in-memory write side of the 2-way sync tests (middleware plan §5,
phase C-2). Not a test module.

`install(test, tables, settings)` sets `two_way.SINK_FACTORY` to build the REAL
`MiddlewareSink` (its validation, its read before every write, its error
mapping) on top of `FakeMiddleware`, an in-memory stand-in for the HTTP
session. So the tests drive `read_table` / `find` / `read_records` / `create`
/ `create_many` / `update` / `delete` exactly as production will, and nothing
ever leaves the process.

The fake serves the SAME `tables` dict the tests' fake reader serves (the
direct source's shape: table id -> {"fields", "records": [{"id", "fields"}]},
with the direct source's field names from the test settings), translated to
what the middleware answers:

  - a row's `id`: for Clusters, Programs and Users the value of its "Record
    ID" column (in the real base that column is the row's own id); a row the
    fake created keeps the id it was created with. For Program Roles the
    row's own id (made a valid record id on first sight)
  - fields: the middleware's KEYS (`airtable_reader.MIDDLEWARE_FIELDS`). A key
    with no logical name there (`origin`, Program Roles' `record_id`) is
    stored in the tables under its label ("Origin", "Record ID"), the
    Airtable name the test tables already use
  - record-id fields (`cluster_record_id`, `employee_record_id`,
    `original_program_record_id`): lists (`ids_as_lists`, the default) or the stored
    text, so both forms can be tested

A write is stored back in the direct shape (a list of ids as "a, b" text; an
empty cell is left out), so a live write is what the next run reads. A table
whose switch is off is not live: the sink simulates and no write reaches the
fake.

Knobs, all on the `FakeMiddleware` (`test.sink` in the fixtures):
  calls              every request: ("GET", entity, (fields...)),
                     ("POST", entity, [cells...]), ("PATCH", entity, id,
                     cells), ("DELETE", entity, id)
  fail[key]          key: a method ("POST") or (method, entity). Value: an
                     exception to raise, an HTTP status, or (status, body)
  fail_at[(m, n)]    the same, for the n-th request (from 0) of method m only
  on_write           called (no arguments) just before a write is applied
  on_get             called with (entity, n) before the n-th GET of an
                     entity is answered (n from 1): change the tables here to
                     stand for Airtable changing between two reads
  ids_as_lists       False: record-id fields are answered as text
  created_record_id  the "Record ID" a created row gets instead of its id
                     (a value, or a function of the new id)
  hide_created       a created row is not shown by later reads
"""

from __future__ import annotations

import json
from typing import Any

import requests

from app.services.airtable_sync import airtable_reader, airtable_writer, middleware_sink, two_way

URL = "https://middleware.test"
API_KEY = "test-middleware-key-0123456789"

_SPECS = {spec.entity: spec for spec in airtable_reader.TABLE_SPECS}
_PATHS = {path: entity for entity, path in airtable_reader.MIDDLEWARE_PATHS.items()}
_RECORD_ID = middleware_sink.RECORD_ID_FIELD


def _is_record_id(value: Any) -> bool:
    try:
        airtable_writer.check_record_id(value)
    except Exception:
        return False
    return isinstance(value, str) and value == value.strip()


def _response(status: int, body: Any = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body if body is not None else {}).encode()
    response.headers["Content-Type"] = "application/json"
    return response


class FakeMiddleware:
    """An in-memory stand-in for the `requests.Session` the sink sends with."""

    def __init__(self, tables: dict, settings: Any) -> None:
        self.tables = tables
        self.settings = settings
        self.calls: list[tuple] = []
        self.fail: dict[Any, Any] = {}
        self.fail_at: dict[tuple[str, int], Any] = {}
        self._seen: dict[str, int] = {}
        self.on_write = None
        self.on_get = None
        self.ids_as_lists = True
        self.created_record_id: Any = None
        self.hide_created = False
        self.profiles: list[str] = []  # the profile of every writer made
        self._own_ids: set[str] = set()  # rows this fake created
        self._hidden: set[str] = set()
        self._counter = 0
        self._gets: dict[str, int] = {}

    # ── what the tests ask ──────────────────────────────────────────────

    def writes(self) -> list[tuple]:
        """Every POST, PATCH and DELETE that reached the middleware (a
        simulated write never does)."""
        return [c for c in self.calls if c[0] != "GET"]

    def gets(self, entity: str | None = None) -> list[tuple]:
        return [c for c in self.calls if c[0] == "GET" and (entity is None or c[1] == entity)]

    def new_id(self) -> str:
        self._counter += 1
        return f"recNEW{self._counter:011d}"

    def row_id(self, entity: str, row: dict) -> str | None:
        """The id the middleware shows for a row of the tables."""
        return self._shown_id(entity, row)

    # ── the tables, as the middleware shows them ────────────────────────

    def _table(self, entity: str) -> dict:
        return self.tables[getattr(self.settings, _SPECS[entity].table_setting)]

    def _direct_name(self, entity: str, name: str) -> str:
        """The direct source's name (the tables' own) of a middleware key:
        its setting, or for a key with no logical name its label."""
        spec = _SPECS[entity]
        logical = next((k for k, v in airtable_reader.MIDDLEWARE_FIELDS[entity].items() if v == name), None)
        if logical is not None:
            for f in (*spec.required, *spec.optional):
                if f.name == logical:
                    for setting in (f.setting, f.fallback):
                        value = getattr(self.settings, setting, None) if setting else None
                        if value:
                            return value
        return airtable_reader.middleware_field_label(name)

    @staticmethod
    def _kind(entity: str, name: str) -> str:
        return middleware_sink.ENTITIES[entity].kind(name)

    def _shown_id(self, entity: str, row: dict) -> str | None:
        if entity == "program_roles":
            if not _is_record_id(row.get("id")):
                row["id"] = self.new_id()  # once: the reader serves the same row
            return row["id"]
        if row.get("id") in self._own_ids:
            return row["id"]
        own = row["fields"].get(self._direct_name(entity, _RECORD_ID))
        if isinstance(own, str) and own.strip():
            return own.strip()
        return row.get("id")

    def _rows(self, entity: str) -> list[tuple[str, dict]]:
        out = []
        for row in self._table(entity)["records"]:
            shown = self._shown_id(entity, row)
            if shown is not None and shown not in self._hidden:
                out.append((shown, row))
        return out

    def _cell_out(self, entity: str, name: str, shown_id: str, row: dict) -> Any:
        direct = self._direct_name(entity, name)
        if name == _RECORD_ID and entity == "program_roles" and direct not in row["fields"]:
            return shown_id  # a formula in the real base: the row's own id
        value = row["fields"].get(direct)
        if value is None:
            return None
        if self._kind(entity, name) == middleware_sink.RECORD_IDS and self.ids_as_lists and isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    def _store(self, entity: str, row: dict, cells: dict) -> None:
        for name, cell in cells.items():
            direct = self._direct_name(entity, name)
            if isinstance(cell, list):
                cell = ", ".join(cell)
            if cell is None or cell == "":
                row["fields"].pop(direct, None)  # Airtable leaves an empty cell out
            else:
                row["fields"][direct] = cell

    # ── the session ─────────────────────────────────────────────────────

    def _failure(self, method: str, entity: str) -> requests.Response | None:
        n = self._seen.get(method, 0)
        self._seen[method] = n + 1
        how = self.fail_at.get((method, n), self.fail.get((method, entity), self.fail.get(method)))
        if how is None:
            return None
        if isinstance(how, BaseException):
            raise how
        if isinstance(how, tuple):
            return _response(how[0], how[1])
        return _response(int(how))

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=None):
        """The read side's call (`middleware_source.MiddlewareClient`): the
        same GET, so a run can read these very tables through the middleware
        source (phase C-3)."""
        return self.request("GET", url, params=params, headers=headers, timeout=timeout, allow_redirects=allow_redirects)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None, allow_redirects=None):  # noqa: A002
        assert url.startswith(URL), "a request for another host"
        assert (headers or {}).get("X-API-Key") == API_KEY, "the key is missing"
        assert timeout is not None and allow_redirects is False
        entity = _PATHS[url[len(URL):]]
        params = list(params or [])
        if method == "GET":
            names = tuple(v for _k, v in params)
            self.calls.append(("GET", entity, names))
            self._gets[entity] = self._gets.get(entity, 0) + 1
            if self.on_get is not None:
                self.on_get(entity, self._gets[entity])
            failed = self._failure(method, entity)
            if failed is not None:
                return failed
            records = []
            for shown, row in self._rows(entity):
                fields = {}
                for name in names:
                    value = self._cell_out(entity, name, shown, row)
                    if value is not None and value != "" and value != []:
                        fields[name] = value
                records.append({"id": shown, "fields": fields})
            return _response(200, {"records": records})

        if method == "POST":
            rows = [dict(r["fields"]) for r in json["records"]]
            self.calls.append(("POST", entity, rows))
        elif method == "PATCH":
            (record,) = json["records"]
            self.calls.append(("PATCH", entity, record["id"], dict(record["fields"])))
        elif method == "DELETE":
            ((_k, rid),) = params
            self.calls.append(("DELETE", entity, rid))
        else:  # pragma: no cover
            raise AssertionError(f"unexpected method {method}")
        if self.on_write is not None:
            self.on_write()
        failed = self._failure(method, entity)
        if failed is not None:
            return failed

        if method == "POST":
            answered = []
            for cells in rows:
                new_id = self.new_id()
                self._own_ids.add(new_id)
                row = {"id": new_id, "fields": {}}
                self._store(entity, row, cells)
                own = self.created_record_id(new_id) if callable(self.created_record_id) else self.created_record_id
                if entity != "program_roles":
                    row["fields"][self._direct_name(entity, _RECORD_ID)] = own or new_id
                elif own:
                    row["fields"][self._direct_name(entity, _RECORD_ID)] = own
                self._table(entity)["records"].append(row)
                if self.hide_created:
                    self._hidden.add(new_id)
                answered.append({"id": new_id, "fields": dict(cells)})
            return _response(200, {"records": answered})
        if method == "PATCH":
            for shown, row in self._rows(entity):
                if shown == record["id"]:
                    self._store(entity, row, record["fields"])
                    return _response(200, {"records": [{"id": shown, "fields": dict(record["fields"])}]})
            return _response(404, {"detail": "not found"})
        table = self._table(entity)
        for shown, row in self._rows(entity):
            if shown == rid:
                table["records"].remove(row)
                return _response(200, {"records": [{"id": rid, "deleted": True}]})
        return _response(404, {"detail": "not found"})


def sink_config(settings: Any) -> middleware_sink.SinkConfig:
    """The sink's config for a test: a table is live when its switch is on
    (`airtable_writer.is_live`, the one rule), whatever the source."""
    return middleware_sink.SinkConfig(
        url=URL,
        api_key=API_KEY,
        writes_on=True,
        live={
            entity: airtable_writer.is_live(settings, switch)
            for entity, switch in middleware_sink.ENTITY_SWITCHES.items()
        },
    )


def make_sink(fake: FakeMiddleware, settings: Any, profile: str = middleware_sink.PROFILE_CLICK) -> middleware_sink.MiddlewareSink:
    """The real sink on the fake session. Waits are skipped."""
    fake.profiles.append(profile)
    return middleware_sink.MiddlewareSink(sink_config(settings), profile=profile, session=fake, sleep=lambda _seconds: None)


def install(test: Any, tables: dict, settings: Any) -> FakeMiddleware:
    """Make every writer of this test go to an in-memory middleware over
    `tables`. Returns the fake (its `calls`, `fail`, ...). Settings are read
    when a writer is made, so a test may flip a switch first."""
    fake = FakeMiddleware(tables, settings)
    previous = two_way.SINK_FACTORY
    two_way.SINK_FACTORY = lambda factory_settings, profile: make_sink(fake, factory_settings, profile)
    test.addCleanup(setattr, two_way, "SINK_FACTORY", previous)
    return fake


def use_real_config(test: Any, fake: FakeMiddleware) -> None:
    """Phase C-3: writers built from the app's OWN sink config
    (`middleware_sink.build_sink_config(settings)`), so the environment's
    switch AIRTABLE_MIDDLEWARE_WRITES and the source really decide whether a
    write is sent. Still the fake's session: nothing leaves the process."""
    previous = two_way.SINK_FACTORY

    def factory(settings: Any, profile: str) -> middleware_sink.MiddlewareSink:
        fake.profiles.append(profile)
        return middleware_sink.MiddlewareSink(
            middleware_sink.build_sink_config(settings), profile=profile, session=fake, sleep=lambda _seconds: None
        )

    two_way.SINK_FACTORY = factory
    test.addCleanup(setattr, two_way, "SINK_FACTORY", previous)


__all__ = ["API_KEY", "URL", "FakeMiddleware", "install", "make_sink", "sink_config", "use_real_config"]
