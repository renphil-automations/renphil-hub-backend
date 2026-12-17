"""Read-only access to Airtable through the colleague's middleware
(AI Docs/plan_airtable_middleware_2026-12-10.md §3.2, §3.3; the middleware's
API reference of 2026-12-07).

One `GET /<path>?fields=...` per table, with the `X-API-Key` header; fields
are named by the middleware's KEYS (`work_email`), never by Airtable field
names, and messages show each key's label. Nothing
here writes: no POST, PATCH or DELETE is ever sent.

Every failure is an `AirtableReadError` with a short message naming the path
and the HTTP status, never the key (it travels in a header) nor the URL.

- Redirects are never followed (`allow_redirects=False`): `requests` would
  send the custom `X-API-Key` header on to another host. A 3xx fails.
- 429: wait RATE_LIMIT_WAIT seconds and retry, at most RETRIES times.
- 502 / 503 / 504 and connection errors: retry after SERVER_ERROR_BACKOFF,
  at most RETRIES times.
- 401, 403, 404, 405, 500 and any other status that is not 200 fail at once;
  so does a read timeout (owner, 2026-12-11). A 403 `FIELDS_NOT_ALLOWED` is a
  `FieldsNotAllowedError` naming the refused fields, so the reader can read
  the table again without them when they are all optional.
- A 200 whose body is not JSON, has no `records` list, or holds a record
  without `id` / `fields` is a read failure.

These waits are for a run (a background thread). The one call made inside
an HTTP request, the mapping screen's options list, uses `quick=True`: a
10 s timeout and no retry or wait at all (plan §3.3, §4.2).

The Designation options (plan §4, MW27): `read_designation_options` is the
ONE adapter that knows the options endpoint's path and answer. Both are
placeholders until the colleague gives the real ones (follow-up b); only
that function, `OPTIONS_PATH`, `parse_designation_options` and their tests
change then.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests

from app.services.airtable_sync.airtable_reader import (
    MIDDLEWARE_DOCUMENTED_FIELDS,
    MIDDLEWARE_PATHS,
    TABLE_SPECS,
    AirtableReadError,
    FieldsNotAllowedError,
    SyncConfig,
    middleware_field_label,
)

logger = logging.getLogger(__name__)

# (connect, read) seconds: a whole table comes in one response (Q9).
REQUEST_TIMEOUT = (10, 120)
RETRIES = 3
# The middleware's doc: "retry after about 30 seconds".
RATE_LIMIT_WAIT = 30
# Before retry 1, 2 and 3 of a 502 / 503 / 504 or a connection error.
SERVER_ERROR_BACKOFF = (5, 15, 45)
RETRY_STATUSES = frozenset({502, 503, 504})
# Inside an HTTP request (the mapping screen): 10 s, no retries (§4.2).
QUICK_TIMEOUT = (10, 10)

# PLACEHOLDER until follow-up b: the options endpoint's path.
OPTIONS_PATH = "/designation-options"
OPTIONS_LABEL = "Designation options"

_LABELS = {spec.entity: spec.label for spec in TABLE_SPECS}


def _scrub(message: str, secret: str) -> str:
    return message.replace(secret, "***") if secret else message


class MiddlewareClient:
    """GETs a table's records. `session` and `sleep` are injectable for the
    tests (a real `requests.Session` with a fake transport adapter mounted,
    and a sleep that records instead of waiting)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._session = session or requests.Session()
        self._sleep = sleep

    def get_records(self, path: str, field_names: list[str], label: str) -> list[dict]:
        response = self._get(path, [("fields", name) for name in field_names], field_names, label)
        return self._records(response, path)

    def get_json(self, path: str, label: str, *, quick: bool = False) -> Any:
        """GET `path` without parameters and return its JSON body.
        `quick`: inside an HTTP request, a 10 s timeout and no retries."""
        response = self._get(path, [], [], label, quick=quick)
        try:
            return response.json()
        except ValueError:
            raise AirtableReadError(f"The middleware's answer for {path} was not valid JSON.") from None

    def _get(
        self, path: str, params: list[tuple[str, str]], field_names: list[str], label: str, *, quick: bool = False
    ) -> requests.Response:
        """One GET with the retry rules above; returns a 200 response or
        raises AirtableReadError. `quick` retries nothing."""
        retries = 0 if quick else RETRIES
        rate_limited = 0
        failures = 0
        while True:
            try:
                response = self._session.get(
                    self._base_url + path,
                    params=params,
                    headers={"X-API-Key": self._api_key, "Accept": "application/json"},
                    timeout=QUICK_TIMEOUT if quick else REQUEST_TIMEOUT,
                    allow_redirects=False,
                )
            except requests.exceptions.ConnectionError as exc:
                # ConnectTimeout is a ConnectionError too; ReadTimeout is not.
                self._log(path, type(exc).__name__, exc)
                if failures < retries:
                    self._sleep(SERVER_ERROR_BACKOFF[failures])
                    failures += 1
                    continue
                after = f", after {RETRIES} retries" if retries else ""
                raise AirtableReadError(
                    f"Could not reach the middleware ({type(exc).__name__}) while reading {path}{after}."
                ) from None
            except requests.RequestException as exc:
                self._log(path, type(exc).__name__, exc)
                raise AirtableReadError(
                    f"Could not reach the middleware ({type(exc).__name__}) while reading {path}."
                ) from None

            status = response.status_code
            if status == 200:
                return response
            self._log(path, f"HTTP {status}", None)
            if status == 429:
                if rate_limited < retries:
                    rate_limited += 1
                    self._sleep(RATE_LIMIT_WAIT)
                    continue
                if not retries:
                    raise AirtableReadError(f"The middleware was rate limited (HTTP 429) while reading {path}.")
                raise AirtableReadError(
                    f"The middleware was still rate limited (HTTP 429) after {RETRIES} retries while reading {path}."
                )
            if status in RETRY_STATUSES:
                if failures < retries:
                    self._sleep(SERVER_ERROR_BACKOFF[failures])
                    failures += 1
                    continue
                if not retries:
                    raise AirtableReadError(f"The middleware answered HTTP {status} while reading {path}.")
                raise AirtableReadError(
                    f"The middleware answered HTTP {status} while reading {path}, still after {RETRIES} retries."
                )
            message = self._status_message(response, status, path, field_names, label)
            refused = self._fields_not_allowed(response, field_names) if status == 403 else []
            if refused:
                # read_snapshot retries once without them when all are optional.
                raise FieldsNotAllowedError(message, refused)
            raise AirtableReadError(message)

    def _status_message(self, response: requests.Response, status: int, path: str, asked: list[str], label: str) -> str:
        if 300 <= status < 400:
            return (
                f"The middleware answered with a redirect (HTTP {status}) for {path}. Redirects are not followed. "
                "Check AIRTABLE_MIDDLEWARE_URL."
            )
        if status == 401:
            return f"The middleware refused the Hub's API key (HTTP 401) while reading {path}."
        if status == 403:
            fields = self._fields_not_allowed(response, asked)
            if fields:
                names = ", ".join(repr(middleware_field_label(f)) for f in fields)
                return (
                    f"Middleware field(s) not allowed: {names} in {label} ({path} answered 403). "
                    "The field may have been deleted in Airtable or removed from the middleware's list."
                )
            return f"The middleware answered HTTP 403 while reading {path}."
        if status == 404:
            return (
                f"The middleware answered HTTP 404 for {path}. Check AIRTABLE_MIDDLEWARE_URL, or the middleware's "
                "paths may have changed."
            )
        if status == 405:
            return f"The middleware does not allow GET on {path} (HTTP 405). Its contract may have changed."
        return f"The middleware answered HTTP {status} while reading {path}."

    @staticmethod
    def _fields_not_allowed(response: requests.Response, asked: list[str]) -> list[str]:
        """`detail.fields` of a `FIELDS_NOT_ALLOWED` 403, kept only where it
        names a field the Hub asked for (the body is the middleware's text:
        nothing else of it reaches a message)."""
        try:
            detail = (response.json() or {}).get("detail")
        except ValueError:
            return []
        if not isinstance(detail, dict) or detail.get("error") != "FIELDS_NOT_ALLOWED":
            return []
        named = detail.get("fields")
        if not isinstance(named, list):
            return []
        return [f for f in asked if f in named]

    @staticmethod
    def _records(response: requests.Response, path: str) -> list[dict]:
        try:
            body = response.json()
        except ValueError:
            raise AirtableReadError(f"The middleware's answer for {path} was not valid JSON.") from None
        records = body.get("records") if isinstance(body, dict) else None
        if not isinstance(records, list):
            raise AirtableReadError(f"The middleware's answer for {path} had no records list.")
        out = []
        for rec in records:
            if (
                not isinstance(rec, dict)
                or not isinstance(rec.get("id"), str)
                or not rec["id"]
                or not isinstance(rec.get("fields"), dict)
            ):
                raise AirtableReadError(f"The middleware's answer for {path} held a record without an id or fields.")
            out.append({"id": rec["id"], "fields": rec["fields"]})
        return out

    def _log(self, path: str, what: str, exc: Exception | None) -> None:
        detail = f": {_scrub(str(exc), self._api_key)}" if exc is not None else ""
        logger.warning("Airtable sync: middleware GET %s failed (%s)%s", path, what, detail)


class MiddlewareSource:
    """The AirtableSource for middleware mode. `table_id` is the entity
    (build_config puts it there); `field_names` is the documented list."""

    def __init__(
        self,
        config: SyncConfig,
        *,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = MiddlewareClient(config.middleware_url or "", config.api_key, session=session, sleep=sleep)

    def field_names(self, table_id: str) -> set[str]:
        return set(MIDDLEWARE_DOCUMENTED_FIELDS[table_id])

    def records(self, table_id: str, field_names: list[str]) -> list[dict[str, Any]]:
        return self._client.get_records(MIDDLEWARE_PATHS[table_id], field_names, _LABELS[table_id])


# ---------------------------------------------------------
# The Designation options (plan §4, MW27): the one adapter
# ---------------------------------------------------------


@dataclass(frozen=True)
class DesignationOption:
    """One option of Program Roles "Designation": Airtable's choice id and
    its current name (trimmed)."""

    id: str
    name: str


def parse_designation_options(body: Any, path: str = OPTIONS_PATH) -> list[DesignationOption]:
    """The options endpoint's answer, in its order. PLACEHOLDER SHAPE (owner,
    2026-12-12): an `id -> name` JSON object, nothing else. Anything that is
    not one, an id or a name that is not non-blank text, or an empty object
    is a read failure: a run fails and the mapping screen shows
    `choices_error`. Names are trimmed; two options may share a name (ids
    are unique, names may not be)."""
    malformed = AirtableReadError(f"The middleware's answer for {path} was not a list of Designation options.")
    if not isinstance(body, dict):
        raise malformed
    if not body:
        raise AirtableReadError("The middleware listed no Designation options.")
    options = []
    for choice_id, name in body.items():
        if not isinstance(choice_id, str) or not choice_id.strip() or not isinstance(name, str) or not name.strip():
            raise malformed
        options.append(DesignationOption(choice_id.strip(), name.strip()))
    return options


def read_designation_options(
    config: SyncConfig,
    *,
    quick: bool = False,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[DesignationOption]:
    """The Designation options as `(id, name)`, in the endpoint's order. A
    run reads them with the run's retries; the mapping screen with
    `quick=True`. Raises AirtableReadError (never carrying the key)."""
    client = MiddlewareClient(config.middleware_url or "", config.api_key, session=session, sleep=sleep)
    return parse_designation_options(client.get_json(OPTIONS_PATH, OPTIONS_LABEL, quick=quick), OPTIONS_PATH)
