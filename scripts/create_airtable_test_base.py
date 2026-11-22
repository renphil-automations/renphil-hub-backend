"""
Create the TEST Airtable base for the 2-way Airtable sync
(AI Docs/plan_airtable_two_way_sync_2026-11-14.md §5.16, owner decision D15).

It copies the STRUCTURE of the four tables the sync reads (Cluster, Public
incl. Finance Dashboard, Users, Program Roles) into an empty test base and
fills them with INVENTED data. The Hub under test then reads from that base and
writes to it, so no real Airtable data is touched while Accept Hub is tested.

What it reads from the real base: the table SCHEMA only (field names, types,
dropdown choices), with the backend's own key and GET requests only. It never
reads a real record and never writes to a real base: the client built from the
backend's key refuses every request that is not a GET.

Settings (in .env or the environment; never put them in chat or in a doc):
  AIRTABLE_TEST_API_KEY   a token for the test base ONLY, with the scopes
                          schema.bases:read, schema.bases:write,
                          data.records:read, data.records:write
  AIRTABLE_TEST_BASE_ID   the test base's id (app...), or its URL

Guards. It refuses when:
  - the test base is one of the backend's real bases;
  - the test token is the backend's own key;
  - the test token can also see a real base (it must be narrow: the Hub under
    test will use it to write).
It never deletes a table, a field or a record.

What it creates:
  1. The four tables, each with the real table's name and primary field.
  2. Every field Airtable's API can create, with the real name, type and
     choices. The ID columns the sync keys on ("Record ID", "Record Id",
     "Cluster Record Id") are plain text in the real tables the sync reads, so
     they are plain text here too, filled by this script.
  3. The links between the four tables. "Cluster" on the programs table is
     text in the real copy but a link in the real SOURCE table; here it is a
     link, with "Related Funds/Programs" as its other side, so the link write
     of plan §5.6.4 can be tested in one base.
  4. The fields only the 2-way WRITES use (plan §5.16, revised 2026-11-21):
     the bridge text fields ("Bridge Field to Cluster Record Id" on the
     programs table; "Bridge Field to Original Employee Record ID" and
     "Bridge Field to Original Program Record ID" on Program Roles) and the
     programs table's "Origin" single select with a "Hub" choice. Names follow
     the writer's settings when they are set (AIRTABLE_SYNC_WRITE_PROGRAMS_
     CLUSTER_BRIDGE_FIELD, ..._PROGRAM_ROLES_EMPLOYEE_BRIDGE_FIELD,
     ..._PROGRAM_ROLES_PROGRAM_BRIDGE_FIELD, ..._PROGRAMS_ORIGIN_FIELD,
     ..._PROGRAMS_ORIGIN_HUB_VALUE), else the plan's defaults. Invented rows
     leave them empty. No automation is set up: the tests check the text the
     Hub writes.
  5. Invented rows (people at example.com), only when all four tables are
     empty: clusters; programs under one, two and no cluster; a program row
     named like a cluster (the C2 alias); people of several statuses; one
     person with several roles; every Designation; and a few deliberate
     problems (a duplicate Program Roles row, a blank Work Email, two people
     with the same Work Email, a role on a program id that doesn't exist).

What it cannot create (Airtable's API has no way): formula, lookup, rollup and
created-time fields, views, Airtable's own sync between bases, a new choice on
an existing select, or a change of a field's type. It prints them. None is
read by the sync. The hand steps left (the three ID columns to RECORD_ID(),
Users "Name" to a formula of First and Last Name) are printed at the end, and
by --check, each marked done or to do.

Safe to re-run: existing tables and fields are left as they are, missing ones
are added, and rows are written only when all four tables are empty.

Run from renphil-hub-backend/, with the venv python:

  Dry run:  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.create_airtable_test_base
  Create:   PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.create_airtable_test_base --commit
  Check:    PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.create_airtable_test_base --check

The dry run (DEFAULT) prints what would be created and sends no write. It
works without the two test settings (it then only shows the plan).
"""

from __future__ import annotations

import argparse
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import requests
from dotenv import dotenv_values

from app.config import get_settings
from app.services.airtable_sync.airtable_reader import SyncConfig, build_config

API = "https://api.airtable.com/v0"
PACE_SECONDS = 0.25  # Airtable allows 5 requests per second per base
ORDER = ("clusters", "programs", "users", "program_roles")
DESCRIPTION = "TEST copy for the RenPhil Hub Airtable sync. Invented data only."

# Field types the API cannot create (Airtable's field model marks them read-only).
COMPUTED = frozenset(
    {
        "formula", "rollup", "multipleLookupValues", "count", "createdTime", "lastModifiedTime",
        "createdBy", "lastModifiedBy", "autoNumber", "button", "aiText", "externalSyncSource",
    }
)
PRIMARY_OK = frozenset(
    {"singleLineText", "multilineText", "email", "url", "phoneNumber", "number", "currency", "percent", "date", "duration"}
)
TEXT_TYPES = frozenset({"singleLineText", "multilineText"})
# In the real SOURCE (Fund & Program Tracker, plan §3.1) the programs table's
# "Cluster" is a link whose other side is the Cluster table's "Related
# Funds/Programs". The copy the sync reads shows both as text.
SOURCE_LINK = ("Cluster", "Related Funds/Programs")


class AirtableError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Airtable:
    """A thin client. `writes=False` refuses everything but GET, so the real
    base can only ever be read. The token never appears in a message."""

    def __init__(self, token: str, *, writes: bool) -> None:
        self._token = token
        self._writes = writes
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"
        self._last = 0.0
        self.sent = 0

    def call(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        if method != "GET" and not self._writes:
            raise RuntimeError(f"refused {method} {path}: this client is read-only")
        for attempt in range(6):
            wait = PACE_SECONDS - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self._session.request(method, f"{API}/{path}", params=params, json=json, timeout=(10, 60))
            except requests.RequestException as exc:
                raise AirtableError(f"could not reach Airtable ({type(exc).__name__}) on {method} {path}") from None
            self.sent += 1
            if r.status_code == 429:  # not processed: safe to send again
                time.sleep(31)
                continue
            if r.status_code >= 500 and method == "GET":
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise AirtableError(f"{method} {path}: HTTP {r.status_code} {self._detail(r)}", r.status_code)
            return r.json()
        raise AirtableError(f"{method} {path}: Airtable kept answering 429 or 5xx")

    def _detail(self, r: requests.Response) -> str:
        try:
            err = r.json().get("error")
        except ValueError:
            err = None
        if isinstance(err, dict):
            text = f"{err.get('type', '')}: {err.get('message', '')}"
        else:
            text = str(err or r.text[:300])
        return text.replace(self._token, "***")

    def tables(self, base: str) -> list[dict]:
        return self.call("GET", f"meta/bases/{base}/tables")["tables"]

    def base_ids(self) -> set[str]:
        out: set[str] = set()
        params: dict = {}
        while True:
            page = self.call("GET", "meta/bases", params=params)
            out.update(b["id"] for b in page.get("bases", []))
            if not page.get("offset"):
                return out
            params = {"offset": page["offset"]}


# ---------------------------------------------------------
# The plan: what to create, from the real schema
# ---------------------------------------------------------


@dataclass
class FieldPlan:
    name: str
    type: str
    options: dict | None = None
    # create: a plain field. link: a link this script creates. inverse: the
    # other side of such a link (appears by itself, then renamed). by_hand:
    # the API can't create it. skip: not needed in the test base.
    action: str = "create"
    note: str = ""
    link_to: str | None = None
    inverse_name: str | None = None
    # A field only the 2-way writes use (write_only_fields): created when
    # missing, left empty in invented rows, checked by hand_steps.
    write_only: bool = False
    required_choices: tuple[str, ...] = ()

    def spec(self, linked_table_id: str | None = None) -> dict:
        out: dict[str, Any] = {"name": self.name, "type": self.type}
        if linked_table_id:
            out["options"] = {"linkedTableId": linked_table_id}
        elif self.options:
            out["options"] = self.options
        return out


@dataclass
class TablePlan:
    entity: str
    name: str
    fields: list[FieldPlan]
    primary: FieldPlan
    real: dict = field(repr=False, default_factory=dict)

    def get(self, name: str) -> FieldPlan | None:
        return next((f for f in self.fields if f.name == name), None)


def write_options(f: dict) -> dict | None:
    """The real field's options, reduced to what a create call accepts."""
    t, o = f["type"], f.get("options") or {}
    if t in ("singleSelect", "multipleSelects"):
        return {"choices": [{"name": c["name"], **({"color": c["color"]} if c.get("color") else {})} for c in o.get("choices", [])]}
    if t == "checkbox":
        return {"icon": o.get("icon", "check"), "color": o.get("color", "greenBright")}
    if t == "date":
        return {"dateFormat": o.get("dateFormat") or {"name": "iso"}}
    if t == "dateTime":
        return {
            "dateFormat": o.get("dateFormat") or {"name": "iso"},
            "timeFormat": o.get("timeFormat") or {"name": "24hour"},
            "timeZone": o.get("timeZone") or "utc",
        }
    if t == "currency":
        return {"precision": o.get("precision", 2), "symbol": o.get("symbol", "$")}
    if t in ("number", "percent"):
        return {"precision": o.get("precision", 0)}
    if t == "rating":
        return {"icon": o.get("icon", "star"), "color": o.get("color", "yellowBright"), "max": o.get("max", 5)}
    if t == "duration":
        return {"durationFormat": o.get("durationFormat", "h:mm")}
    if t == "multipleAttachments":
        return {"isReversed": bool(o.get("isReversed", False))}
    return None


def write_only_fields(settings: Any) -> dict[str, list[FieldPlan]]:
    """The fields the 2-way writes need in the test base (plan §5.16, "By
    hand", revised 2026-11-21), by entity. Named as the writer's settings name
    them once they exist, else the plan's defaults."""

    def setting(name: str, default: str) -> str:
        return (getattr(settings, name, None) or "").strip() or default

    hub = setting("AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_HUB_VALUE", "Hub")
    note = "for the 2-way writes; the sync doesn't read it"
    return {
        "programs": [
            FieldPlan(setting("AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_BRIDGE_FIELD", "Bridge Field to Cluster Record Id"),
                      "singleLineText", note=note, write_only=True),
            FieldPlan(setting("AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD", "Origin"), "singleSelect",
                      {"choices": [{"name": hub}]}, note=note, write_only=True, required_choices=(hub,)),
        ],
        "program_roles": [
            FieldPlan(setting("AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_BRIDGE_FIELD",
                              "Bridge Field to Original Employee Record ID"),
                      "singleLineText", note=note, write_only=True),
            FieldPlan(setting("AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_BRIDGE_FIELD",
                              "Bridge Field to Original Program Record ID"),
                      "singleLineText", note=note, write_only=True),
        ],
    }


def _add_write_only(plans: dict[str, TablePlan], extra: dict[str, list[FieldPlan]]) -> None:
    """Add the write-only fields to the plan. One the real table already has
    keeps the real definition (plus any required choice it lacks)."""
    for entity, fields in extra.items():
        p = plans[entity]
        for fp in fields:
            existing = p.get(fp.name)
            if existing is None:
                p.fields.append(fp)
                continue
            existing.write_only, existing.required_choices = True, fp.required_choices
            if existing.type in ("singleSelect", "multipleSelects") and fp.required_choices:
                have = [c["name"] for c in (existing.options or {}).get("choices", [])]
                extra_choices = [{"name": c} for c in fp.required_choices if c not in have]
                if extra_choices:
                    existing.options = {"choices": [*(existing.options or {}).get("choices", []), *extra_choices]}


def build_plan(
    cfg: SyncConfig, real_tables: list[dict], extra: dict[str, list[FieldPlan]] | None = None
) -> dict[str, TablePlan]:
    by_id = {t["id"]: t for t in real_tables}
    by_name = {t["name"]: t for t in real_tables}
    real: dict[str, dict] = {}
    for rt in cfg.tables:
        t = by_id.get(rt.table_id) or by_name.get(rt.table_id)
        if t is None:
            raise SystemExit(f"The {rt.spec.label} table ({rt.spec.table_setting}) is not in the real base.")
        real[rt.spec.entity] = t
    entity_of = {t["id"]: e for e, t in real.items()}
    home = {f["id"]: (e, f) for e, t in real.items() for f in t["fields"]}
    rank = {e: i for i, e in enumerate(ORDER)}

    plans: dict[str, TablePlan] = {}
    for entity in ORDER:
        t = real[entity]
        fields: list[FieldPlan] = []
        for f in t["fields"]:
            fp, o = FieldPlan(f["name"], f["type"]), f.get("options") or {}
            if f["type"] in COMPUTED:
                fp.action = "by_hand"
                fp.note = f"formula {o['formula']}" if f["type"] == "formula" and o.get("formula") else f["type"]
            elif f["type"] == "multipleRecordLinks":
                target, inverse = entity_of.get(o.get("linkedTableId")), home.get(o.get("inverseLinkFieldId"))
                if target is None:
                    fp.action, fp.note = "skip", "links to a table outside these four"
                elif inverse is None or rank[entity] > rank[target] or (entity == target and f["id"] < inverse[1]["id"]):
                    fp.action, fp.link_to = "link", target
                    fp.inverse_name = inverse[1]["name"] if inverse else None
                else:
                    fp.action = "inverse"
                    fp.note = f"other side of {inverse[1]['name']!r} in {real[inverse[0]]['name']}"
            else:
                fp.options = write_options(f)
            fields.append(fp)
        primary = fields[[f["id"] for f in t["fields"]].index(t["primaryFieldId"])]
        if primary.action != "create" or primary.type not in PRIMARY_OK:
            primary.note = f"{primary.type} in the real table; plain text here (it is the primary field)"
            primary.type, primary.options, primary.action = "singleLineText", None, "create"
        plans[entity] = TablePlan(entity, t["name"], fields, primary, real=t)

    # The source's Cluster link (see SOURCE_LINK).
    src, other = plans["programs"].get(SOURCE_LINK[0]), plans["clusters"].get(SOURCE_LINK[1])
    if src and other and src.type in TEXT_TYPES and other.type in TEXT_TYPES and src is not plans["programs"].primary:
        src.type, src.options, src.action, src.link_to, src.inverse_name = "multipleRecordLinks", None, "link", "clusters", other.name
        src.note = "text in the real copy; a link here, as in the real source table"
        other.action, other.note = "inverse", f"other side of {src.name!r} in {plans['programs'].name}"
    if extra:
        _add_write_only(plans, extra)
    return plans


def print_plan(plans: dict[str, TablePlan], cfg: SyncConfig) -> None:
    for entity in ORDER:
        p, rt = plans[entity], cfg.table(entity)
        read = {airtable: logical for logical, airtable in {**rt.required, **rt.optional}.items()}
        print(f"\n{p.name}  ({len(p.fields)} fields in the real table)")
        for f in p.fields:
            what = {
                "create": f.type,
                "link": f"link to {plans[f.link_to].name}" if f.link_to else "link",
                "inverse": "appears with its link",
                "by_hand": "NOT created (API can't)",
                "skip": "NOT created",
            }[f.action]
            marks = (
                ("primary " if f is p.primary else "")
                + (f"sync:{read[f.name]} " if f.name in read else "")
                + ("2-way write " if f.write_only else "")
            )
            print(f"   {f.name[:40]:40} {what:28} {marks}{('(' + f.note + ')') if f.note else ''}")
        missing = [n for n in read if p.get(n) is None]
        if missing:
            print(f"   configured for the sync but not in the real table: {missing}")


# ---------------------------------------------------------
# Structure
# ---------------------------------------------------------


class Builder:
    def __init__(self, test: Airtable, base: str, plans: dict[str, TablePlan]) -> None:
        self.test, self.base, self.plans = test, base, plans
        self.problems: list[str] = []
        self.tables: dict[str, dict] = {}
        self.refresh()

    def refresh(self) -> None:
        self.tables = {t["name"]: t for t in self.test.tables(self.base)}

    def table(self, entity: str) -> dict:
        return self.tables[self.plans[entity].name]

    def _add_field(self, entity: str, fp: FieldPlan, linked_table_id: str | None = None) -> bool:
        path = f"meta/bases/{self.base}/tables/{self.table(entity)['id']}/fields"
        spec = fp.spec(linked_table_id)
        try:
            self.test.call("POST", path, json=spec)
        except AirtableError as exc:
            if exc.status != 422 or linked_table_id or "options" not in spec or fp.type in ("singleSelect", "multipleSelects"):
                self.problems.append(f"{self.plans[entity].name}.{fp.name} ({fp.type}): {exc}")
                return False
            try:  # some types take no options on create
                self.test.call("POST", path, json={"name": fp.name, "type": fp.type})
            except AirtableError as exc2:
                self.problems.append(f"{self.plans[entity].name}.{fp.name} ({fp.type}): {exc2}")
                return False
        print(f"   + {self.plans[entity].name}.{fp.name}")
        return True

    def build(self) -> None:
        for entity in ORDER:
            p = self.plans[entity]
            if p.name in self.tables:
                print(f"   = table {p.name!r} is already there")
                continue
            self.test.call(
                "POST", f"meta/bases/{self.base}/tables",
                json={"name": p.name, "description": DESCRIPTION, "fields": [p.primary.spec()]},
            )
            print(f"   + table {p.name!r}")
        self.refresh()

        for entity in ORDER:
            p = self.plans[entity]
            have = {f["name"] for f in self.table(entity)["fields"]}
            for fp in p.fields:
                if fp.action == "create" and fp.name not in have:
                    self._add_field(entity, fp)
        self.refresh()

        for entity in ORDER:
            for fp in self.plans[entity].fields:
                if fp.action == "link":
                    self._link(entity, fp)

    def _link(self, entity: str, fp: FieldPlan) -> None:
        label = f"{self.plans[entity].name}.{fp.name}"
        existing = next((f for f in self.table(entity)["fields"] if f["name"] == fp.name), None)
        if existing is None:
            if not self._add_field(entity, fp, linked_table_id=self.table(fp.link_to)["id"]):
                return
            self.refresh()
            existing = next(f for f in self.table(entity)["fields"] if f["name"] == fp.name)
        elif existing["type"] != "multipleRecordLinks":
            self.problems.append(f"{label} is there as {existing['type']}, not a link. Change it by hand.")
            return
        if not fp.inverse_name:
            return
        other = self.table(fp.link_to)
        inverse_id = (existing.get("options") or {}).get("inverseLinkFieldId")
        inverse = next((f for f in other["fields"] if f["id"] == inverse_id), None)
        if inverse is None:
            self.problems.append(f"{label}: its other side was not found in {other['name']}")
        elif inverse["name"] != fp.inverse_name:
            if any(f["name"] == fp.inverse_name for f in other["fields"]):
                self.problems.append(
                    f"{other['name']}.{inverse['name']} should be named {fp.inverse_name!r}, but another field has that name"
                )
                return
            old_name = inverse["name"]
            try:
                self.test.call(
                    "PATCH", f"meta/bases/{self.base}/tables/{other['id']}/fields/{inverse['id']}", json={"name": fp.inverse_name}
                )
            except AirtableError as exc:
                self.problems.append(f"renaming {other['name']}.{old_name} to {fp.inverse_name!r}: {exc}")
                return
            print(f"   ~ {other['name']}.{old_name!r} (the other side of {fp.name!r}) renamed to {fp.inverse_name!r}")
            self.refresh()


# ---------------------------------------------------------
# Invented data
# ---------------------------------------------------------

CLUSTER_NAMES = ("Open Science", "Climate Tools", "Public Health Data", "Education Futures", "Civic Technology", "Materials Discovery")
# (name, indexes into CLUSTER_NAMES). The last row is a C2 alias: a program
# row with no cluster whose name equals a cluster's.
PROGRAM_ROWS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("Protein Design Fund", (0,)),
    ("Lab Automation Program", (0,)),
    ("Reproducibility Fellowship", (0,)),
    ("Grid Storage Fund", (1,)),
    ("Ocean Sensors Program", (1,)),
    ("Carbon Accounting Tools", (1, 4)),
    ("Outbreak Forecasting", (2,)),
    ("Clinical Data Commons", (2, 0)),
    ("Tutoring at Scale", (3,)),
    ("Teacher Tools Fund", (3,)),
    ("Open Permits", (4,)),
    ("Benefits Navigator", (4,)),
    ("Battery Materials Program", (5,)),
    ("Catalyst Screening Fund", (5,)),
    ("Unclustered Pilot", ()),
    ("Exploratory Scoping", ()),
    ("Open Science", ()),
)
ALIAS_PROGRAM = len(PROGRAM_ROWS) - 1
FIRST_NAMES = (
    "Avery", "Blake", "Casey", "Devon", "Emery", "Finley", "Gray", "Harper", "Indigo", "Jules",
    "Kai", "Logan", "Morgan", "Noor", "Oakley", "Parker", "Quinn", "Reese", "Sage", "Tatum",
    "Uma", "Vesper", "Wren", "Xen", "Yael", "Zion", "Arden", "Briar", "Cove", "Dale",
)
LAST_NAMES = (
    "Testwell", "Mockford", "Sampleton", "Dummett", "Placeholder", "Fixture", "Stubbins", "Trialway", "Demoine", "Proofley",
)
POSITIONS = ("Program Lead", "Program Associate", "Operations Manager", "Research Fellow", "Senior Advisor", "Program Designate", "Analyst")
MISSING_PROGRAM_ID = "recTESTMISSING0001"
EPOCH = date(2024, 1, 1)


@dataclass
class Person:
    first: str
    last: str
    work_email: str | None
    status: str  # wanted Status; the nearest real choice is used
    roles: list[tuple[int | None, int]] = field(default_factory=list)  # (program index or None = missing id, designation index)
    alias_email: str | None = None
    former: bool = False

    @property
    def name(self) -> str:
        return f"{self.first} {self.last}"


def people(designations: int) -> list[Person]:
    rng = random.Random(2026)
    out: list[Person] = []
    for i, first in enumerate(FIRST_NAMES):
        last = LAST_NAMES[i % len(LAST_NAMES)]
        out.append(Person(first, last, f"{first}.{last}".lower() + "@example.com", "Active"))
    cycle = 0
    for i, person in enumerate(out[:27]):  # the last three have no Program Roles row
        for program in rng.sample(range(len(PROGRAM_ROWS) - 1), 3 if i == 0 else rng.choice((1, 1, 2))):
            person.roles.append((program, cycle % max(designations, 1)))
            cycle += 1
    out[5].roles.append((ALIAS_PROGRAM, 0))  # a role on the cluster's alias row
    dup = out[6].roles[0]
    out[6].roles.append((dup[0], (dup[1] + 1) % max(designations, 1)))  # duplicate pair, another Designation
    out[7].roles.append((None, 0))  # a program id that doesn't exist
    for i in (2, 9, 14):
        out[i].alias_email = f"{out[i].first}.alias".lower() + "@example.com"
    for i in (20, 21, 22):
        out[i].status, out[i].former = "Former Employee", True
    out[23].status = "Onboarding"
    out[26].work_email = out[25].work_email  # two people, one Work Email
    out[28].work_email = None  # blank Work Email
    return out


def _choices(f: dict) -> list[str]:
    return [c["name"] for c in (f.get("options") or {}).get("choices", [])]


def _auto(f: dict, rng: random.Random, label: str) -> Any:
    """An invented value for a field nothing below sets, by its type."""
    t = f["type"]
    if t == "singleSelect":
        return rng.choice(_choices(f)) if _choices(f) else None
    if t == "multipleSelects":
        return rng.sample(_choices(f), min(len(_choices(f)), rng.choice((1, 2)))) or None
    if t == "checkbox":
        return rng.random() < 0.3 or None
    if t == "url":
        return "https://example.com/test/" + re.sub(r"[^a-z0-9]+", "-", f"{label} {f['name']}".lower()).strip("-")
    if t == "date":
        return (EPOCH + timedelta(days=rng.randrange(0, 600))).isoformat()
    if t == "dateTime":
        return (EPOCH + timedelta(days=rng.randrange(0, 600))).isoformat() + "T15:00:00.000Z"
    if t in ("currency", "number", "percent"):
        return rng.randrange(1, 500) * 1000 if t == "currency" else rng.randrange(1, 100)
    if t == "richText":
        return f"Test notes for {label}."
    return None  # text, email, attachments, collaborators: left blank


class Filler:
    def __init__(self, builder: Builder, cfg: SyncConfig) -> None:
        self.b, self.cfg, self.test, self.base = builder, cfg, builder.test, builder.base
        self.rng = random.Random(1114)

    def _names(self, entity: str) -> dict[str, str]:
        rt = self.cfg.table(entity)
        return {**rt.optional, **rt.required}  # logical -> Airtable field name

    def _writable(self, entity: str) -> dict[str, dict]:
        return {f["name"]: f for f in self.b.table(entity)["fields"] if f["type"] not in COMPUTED}

    def _pick(self, entity: str, field_name: str | None, wanted: str) -> str | None:
        """`wanted` if it is one of the field's choices, else its first choice."""
        f = self._writable(entity).get(field_name or "")
        if f is None:
            return None
        choices = _choices(f)
        return wanted if wanted in choices else (choices[0] if choices else None)

    def _row(self, entity: str, explicit: dict[str | None, Any], label: str) -> dict:
        """`explicit` (by Airtable field name) wins, None meaning "leave
        blank"; every other writable non-link field gets an invented value."""
        out: dict[str, Any] = {}
        write_only = {fp.name for fp in self.b.plans[entity].fields if fp.write_only}
        for name, f in self._writable(entity).items():
            if name in explicit:
                value = explicit[name]
            elif f["type"] == "multipleRecordLinks" or name in write_only:
                continue  # links are set explicitly; bridges and Origin stay empty (Hub writes fill them)
            else:
                value = _auto(f, self.rng, label)
            if value is None or value == [] or value == "":
                continue
            if f["type"] == "multipleSelects" and not isinstance(value, list):
                value = [value]
            out[name] = value
        return out

    def _create(self, entity: str, rows: list[dict]) -> list[str]:
        ids: list[str] = []
        path = f"{self.base}/{self.b.table(entity)['id']}"
        for i in range(0, len(rows), 10):
            page = self.test.call("POST", path, json={"records": [{"fields": r} for r in rows[i : i + 10]]})
            ids.extend(rec["id"] for rec in page["records"])
        print(f"   + {len(ids)} rows in {self.b.table(entity)['name']}")
        return ids

    def _update(self, entity: str, updates: list[tuple[str, dict]]) -> None:
        writable = self._writable(entity)
        clean = [(rid, {k: v for k, v in fields.items() if k in writable and v not in (None, "")}) for rid, fields in updates]
        clean = [(rid, fields) for rid, fields in clean if fields]
        path = f"{self.base}/{self.b.table(entity)['id']}"
        for i in range(0, len(clean), 10):
            self.test.call("PATCH", path, json={"records": [{"id": rid, "fields": fields} for rid, fields in clean[i : i + 10]]})

    def _links_to(self, entity: str, target: str) -> list[str]:
        target_id = self.b.table(target)["id"]
        return [
            f["name"] for f in self.b.table(entity)["fields"]
            if f["type"] == "multipleRecordLinks" and (f.get("options") or {}).get("linkedTableId") == target_id
        ]

    def empty(self) -> bool:
        full = []
        for entity in ORDER:
            t = self.b.table(entity)
            if self.test.call("GET", f"{self.base}/{t['id']}", params={"pageSize": 1}).get("records"):
                full.append(t["name"])
        if full:
            print(f"   = rows NOT written: {', '.join(full)} already hold rows (rows go in only when all four tables are empty)")
        return not full

    def fill(self) -> None:
        c, p, u, r = (self._names(e) for e in ORDER)

        cluster_ids = self._create("clusters", [self._row("clusters", {c["name"]: n, c["record_id"]: None}, n) for n in CLUSTER_NAMES])
        self._update("clusters", [(rid, {c["record_id"]: rid}) for rid in cluster_ids])

        rows = []
        for name, clusters in PROGRAM_ROWS:
            ids = [cluster_ids[i] for i in clusters]
            explicit: dict[str | None, Any] = {p["name"]: name, p["record_id"]: None, p["cluster_record_ids"]: ", ".join(ids) or None}
            explicit.update({link: ids for link in self._links_to("programs", "clusters")})
            rows.append(self._row("programs", explicit, name))
        program_ids = self._create("programs", rows)
        self._update("programs", [(rid, {p["record_id"]: rid}) for rid in program_ids])

        designations = _choices(self._writable("program_roles").get(r["designation"], {}))
        staff = people(len(designations))
        rows = []
        for i, person in enumerate(staff):
            fellow = i % 9 == 4
            explicit = {
                u["name"]: person.name,
                u["record_id"]: None,
                u["work_email"]: person.work_email,
                u["alias_email"]: person.alias_email,
                u.get("first_name"): person.first,
                u.get("last_name"): person.last,
                u.get("personal_email"): f"{person.first}.{person.last}.home".lower() + "@example.com",
                u.get("status"): self._pick("users", u.get("status"), person.status),
                u.get("employment_type"): self._pick("users", u.get("employment_type"), "Fellow" if fellow else "Full-time US"),
                u.get("position"): POSITIONS[i % len(POSITIONS)],
                u.get("home_address"): f"{100 + i} Test Street, Sampletown",
                u.get("bio"): f"{person.first} is an invented person used to test the Hub's Airtable sync.",
                u.get("scope_of_work"): f"Test scope of work for {person.name}.",
                u.get("program"): None,
                "Program Record IDs": None,
            }
            if not person.former:
                explicit[u.get("end_date")] = None
            rows.append(self._row("users", explicit, person.name))
        user_ids = self._create("users", rows)

        rows, per_user = [], {uid: ([], []) for uid in user_ids}
        for uid, person in zip(user_ids, staff):
            for program, designation in person.roles:
                pid = program_ids[program] if program is not None else MISSING_PROGRAM_ID
                pname = PROGRAM_ROWS[program][0] if program is not None else "(a program that does not exist)"
                per_user[uid][0].append(pname)
                per_user[uid][1].append(pid)
                explicit = {
                    self.b.plans["program_roles"].primary.name: f"{person.name} | {pname}",
                    r["employee_record_id"]: uid,
                    r["program_record_id"]: pid,
                    r["designation"]: designations[designation] if designations else None,
                    "Employee": person.name,
                    "Name (from Employee)": person.name,
                    "Program": pname,
                    "User Work Email": person.work_email,
                }
                explicit.update({link: [uid] for link in self._links_to("program_roles", "users")})
                explicit.update({link: [program_ids[program]] if program is not None else None for link in self._links_to("program_roles", "programs")})
                rows.append(self._row("program_roles", explicit, person.name))
        self._create("program_roles", rows)
        self._update(
            "users",
            [(uid, {u["record_id"]: uid, u.get("program") or "": ", ".join(names), "Program Record IDs": ", ".join(ids)})
             for uid, (names, ids) in per_user.items()],
        )


# ---------------------------------------------------------
# Check, and what to do next
# ---------------------------------------------------------


def check(builder: Builder, cfg: SyncConfig) -> bool:
    ok = True
    print("\nCheck: everything the sync reads")
    for entity in ORDER:
        p, rt = builder.plans[entity], cfg.table(entity)
        t = builder.tables.get(p.name)
        if t is None:
            print(f"   MISSING table {p.name!r}")
            ok = False
            continue
        have = {f["name"]: f["type"] for f in t["fields"]}
        real = {f["name"]: f["type"] for f in p.real["fields"]}
        for names, required in ((rt.required, True), (rt.optional, False)):
            for logical, name in names.items():
                if name not in real and not required:
                    continue  # not in the real table either
                if name not in have:
                    print(f"   MISSING {p.name}.{name} (sync:{logical}{', required' if required else ''})")
                    ok = ok and not required
                elif have[name] != real.get(name):
                    print(f"   note: {p.name}.{name} is {have[name]} here, {real.get(name)} in the real table")
        print(f"   {p.name}: {len(have)} fields")
    print("   Result:", "the sync can read this base" if ok else "NOT ready")
    return ok


def next_steps(builder: Builder, cfg: SyncConfig) -> None:
    plans = builder.plans
    by_hand = [(p.name, f) for p in plans.values() for f in p.fields if f.action == "by_hand"]
    skipped = [(p.name, f) for p in plans.values() for f in p.fields if f.action == "skip"]
    if by_hand or skipped:
        print("\nNot created (the sync reads none of these):")
        for table, f in by_hand:
            print(f"   {table}.{f.name}: {f.note}. Add by hand only if you want the base to look complete.")
        for table, f in skipped:
            print(f"   {table}.{f.name}: {f.note}")
    hand_steps(builder, cfg)
    print("\nTo point a backend at this base (a backend with its OWN database, plan O-9, D25), set in its env file:")
    for setting in ("RENPHIL_HUB_BASE_ID", "AIRTABLE_FUND_PROGRAM_BASE_ID", "AIRTABLE_FUNDRAISING_BASE_ID"):
        print(f"   {setting}={builder.base}")
    for entity in ORDER:
        t = builder.tables.get(plans[entity].name)
        table_id = t["id"] if t else "(table not created)"
        print(f"   {cfg.table(entity).spec.table_setting}={table_id}")
        print(f"   AIRTABLE_SYNC_WRITE_{WRITE_PREFIX[entity]}_BASE={builder.base}")
        print(f"   AIRTABLE_SYNC_WRITE_{WRITE_PREFIX[entity]}_TABLE={table_id}")
    print("   AIRTABLE_API_KEY=<the test token>")
    print("   AIRTABLE_SYNC_WRITE_API_KEY=<the test token>")
    print(
        "   All three base ids point here so no fallback reaches a real base. Other features that read these\n"
        "   bases on that backend read the test base too (or fail: their tables aren't in it)."
    )


# The writer's settings prefix per entity (AIRTABLE_SYNC_WRITE_<prefix>_BASE / _TABLE).
WRITE_PREFIX = {"clusters": "CLUSTERS", "programs": "PROGRAMS", "users": "USERS", "program_roles": "PROGRAM_ROLES"}


def _live_field(builder: Builder, entity: str, name: str | None) -> dict | None:
    t = builder.tables.get(builder.plans[entity].name)
    return next((f for f in (t or {}).get("fields", []) if f["name"] == name), None) if name else None


def hand_steps(builder: Builder, cfg: SyncConfig) -> None:
    """What the 2-way tests still need in the test base, each marked done or
    to do from the base as it is now (plan §5.16, "By hand")."""
    plans = builder.plans

    print("\nFields for the 2-way writes (this script adds them when missing):")
    for entity in ORDER:
        for fp in plans[entity].fields:
            if not fp.write_only:
                continue
            f = _live_field(builder, entity, fp.name)
            done = False
            if f is None:
                state = "MISSING: run with --commit to add it"
            elif fp.type in TEXT_TYPES and f["type"] not in TEXT_TYPES:
                state = f"is {f['type']}, must be text: change it by hand"
            elif fp.type == "singleSelect" and f["type"] != "singleSelect":
                state = f"is {f['type']}, must be a single select: change it by hand"
            elif missing := [c for c in fp.required_choices if c not in _choices(f)]:
                state = f"lacks the choice {', '.join(map(repr, missing))}: add it by hand (the API can't)"
            else:
                done = True
                state = f"{f['type']}" + (f", choices {_choices(f)}" if fp.required_choices else "")
            print(f"   [{'x' if done else ' '}] {plans[entity].name}.{fp.name}: {state}")

    def is_formula(f: dict | None, needle: str = "") -> bool:
        if f is None or f["type"] != "formula":
            return False
        return needle in ((f.get("options") or {}).get("formula") or "").replace(" ", "")

    print("\nBy hand in Airtable's UI (the API can't make a formula or change a field's type):")
    for entity in ("clusters", "programs", "users"):
        name = cfg.table(entity).required["record_id"]
        done = is_formula(_live_field(builder, entity, name), "RECORD_ID()")
        print(
            f"   [{'x' if done else ' '}] {plans[entity].name}.{name}: type Formula, RECORD_ID(). Before testing rows "
            "CREATED by Accept Hub; the values stay the same (each row's own id is already there)."
        )
    users = {**cfg.table("users").optional, **cfg.table("users").required}
    name, first, last = users.get("name"), users.get("first_name"), users.get("last_name")
    if name:
        done = is_formula(_live_field(builder, "users", name))
        formula = f'TRIM({{{first}}} & " " & {{{last}}})' if first and last else "First Name & Last Name"
        print(
            f"   [{'x' if done else ' '}] {plans['users'].name}.{name}: type Formula, {formula}. Before testing HR "
            "fields and new people (in the original table it is a formula, so the Hub must never be able to write it)."
        )
    print(
        "   Withdrawn (2026-11-21): no lookup of \"Cluster Record Id\" through \"Program Cluster\"; the Hub writes the\n"
        "   bridge field instead. Optional, to test the full loop by hand: after a Hub write, fill the target fields\n"
        "   as the colleague's automation would and empty the bridge, then run the sync (plan §5.16)."
    )


# ---------------------------------------------------------


def _test_setting(name: str) -> str | None:
    value = os.environ.get(name) or dotenv_values(".env").get(name) or ""
    return value.strip() or None


def main() -> int:
    parser = argparse.ArgumentParser(description="Create the test Airtable base for the 2-way sync.")
    parser.add_argument("--commit", action="store_true", help="create the tables, fields and rows (default: dry run)")
    parser.add_argument("--check", action="store_true", help="only check that the test base has what the sync reads")
    parser.add_argument("--no-data", action="store_true", help="create the structure, write no rows")
    args = parser.parse_args()

    settings = get_settings()
    cfg = build_config(settings)
    real = Airtable(cfg.api_key, writes=False)  # the real base: GET only, schema only
    plans = build_plan(cfg, real.tables(cfg.base_id), write_only_fields(settings))
    if not args.check:
        print("PLAN (from the real tables' schema; no real record was read)")
        print_plan(plans, cfg)
        staff = people(6)
        print(
            f"\nInvented rows: {len(CLUSTER_NAMES)} clusters, {len(PROGRAM_ROWS)} programs, {len(staff)} people, "
            f"{sum(len(s.roles) for s in staff)} program roles"
        )

    token, base_raw = _test_setting("AIRTABLE_TEST_API_KEY"), _test_setting("AIRTABLE_TEST_BASE_ID")
    if not token or not base_raw:
        print("\nAIRTABLE_TEST_API_KEY and AIRTABLE_TEST_BASE_ID are not both set: nothing more to do (see the docstring).")
        return 2 if (args.commit or args.check) else 0
    found = re.search(r"app[A-Za-z0-9]{14}", base_raw)
    if not found:
        print("\nAIRTABLE_TEST_BASE_ID holds no base id (app followed by 14 characters).")
        return 2
    base = found.group(0)
    real_bases = {cfg.base_id, settings.AIRTABLE_FUND_PROGRAM_BASE_ID, settings.AIRTABLE_FUNDRAISING_BASE_ID}
    if base in real_bases:
        print("\nREFUSED: AIRTABLE_TEST_BASE_ID is one of the backend's real bases.")
        return 2
    if token == cfg.api_key:
        print("\nREFUSED: AIRTABLE_TEST_API_KEY is the backend's own key. Use a token for the test base only.")
        return 2

    test = Airtable(token, writes=args.commit)
    try:
        visible = test.base_ids()
        if base not in visible:
            print(f"\nREFUSED: the test token cannot see base {base}.")
            return 2
        if visible & real_bases:
            print("\nREFUSED: the test token can also see a real base. Give it access to the test base only.")
            return 2
        builder = Builder(test, base, plans)
        if args.check:
            ok = check(builder, cfg)
            next_steps(builder, cfg)
            return 0 if ok else 1
        there = [plans[e].name for e in ORDER if plans[e].name in builder.tables]
        print(f"\nTest base {base}: {len(builder.tables)} table(s) now; of the four, already there: {there or 'none'}")
        if not args.commit:
            print("DRY RUN: nothing was created. Run again with --commit.")
            return 0
        print("\nCreating")
        builder.build()
        builder.refresh()
        if builder.problems:
            print("\nPROBLEMS (create these by hand, or fix and run again):")
            for problem in builder.problems:
                print(f"   {problem}")
        ok = check(builder, cfg)
        print("\nRows")
        if args.no_data:
            print("   = rows NOT written (--no-data)")
        elif not ok:
            print("   = rows NOT written: a field the sync needs is missing (see the check above)")
        else:
            filler = Filler(builder, cfg)
            if filler.empty():
                filler.fill()
        next_steps(builder, cfg)
        print(f"\n{test.sent} requests sent to the test base, {real.sent} (GET) to the real one.")
        return 0 if ok and not builder.problems else 1
    except AirtableError as exc:
        print(f"\nFAILED: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
