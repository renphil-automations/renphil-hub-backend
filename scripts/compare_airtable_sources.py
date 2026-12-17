"""
Compare the Airtable sync's two sources before the cutover
(AI Docs/plan_airtable_middleware_2026-12-10.md §3.7, A-3).

Reads all four tables both ways, the direct read of the synced copies
(pyairtable, the sync's table / field settings) and the colleague's
middleware (AIRTABLE_MIDDLEWARE_URL / _API_KEY, field keys), and prints per
table:

  - row counts;
  - record ids on one side only (count, then the ids);
  - record ids that appear more than once, or are blank;
  - per field, the number of matched rows whose normalized value differs.
    Users fields: never a value (personal data), only the SHAPE of each side
    (type, list length, record-id look, blank). Clusters, Programs and
    Program Roles (names, ids, Designations): the differing values;
  - fields read on one side only (for example Department, which the Users
    copy doesn't have);
  - middleware only: records whose "Record ID" field is not their own id (Q8).

Headshots are compared by attachment id: each person counted there would
get their headshot uploaded to R2 again on the first middleware run.

Read-only: GET requests only, no database, nothing written anywhere. The
keys are never printed (errors name the table and the HTTP status only).
It cannot see Hub-side effects: the Department conflicts show up in the
middleware Preview, not here.

Run from renphil-hub-backend/, with .env holding both the direct settings
and the middleware ones (AIRTABLE_SYNC_SOURCE is ignored):

  .venv/Scripts/python.exe scripts/compare_airtable_sources.py [--examples N] [--env-file PATH]

`--examples` caps each list of ids or values (default 20; 0 = no cap).
`--env-file` reads that file INSTEAD of .env (environment variables still
win), e.g. ../local-2way-test/backend-2way.env with the local fake
middleware (local-2way-test/tools/fake_middleware.py) running.
Exit code: 0 compared, 1 a setting is missing, 2 a read failed.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.airtable_sync import airtable_reader, normalize  # noqa: E402
from app.services.airtable_sync.airtable_reader import (  # noqa: E402
    SOURCE_AIRTABLE,
    SOURCE_MIDDLEWARE,
    TABLE_SPECS,
    AirtableReadError,
    AirtableSyncConfigError,
    FieldsNotAllowedError,
    ResolvedTable,
    SyncConfig,
)

SIDES = ("direct", "middleware")
# Tables whose values hold no personal data, so differing values are printed.
VALUES_SHOWN = frozenset({"clusters", "programs", "program_roles"})
REC_ID = re.compile(r"^rec[A-Za-z0-9]{14}$")
NOTES = {
    "cluster_links": "a link holds the linked table's record ids, which can differ between the copies and the originals",
    "headshot": "compared by attachment id: each person counted here would get their headshot uploaded again",
}


# ---------------------------------------------------------
# Reading
# ---------------------------------------------------------


@dataclass
class TableRead:
    entity: str
    label: str
    kinds: dict[str, str]  # logical name -> normalizer kind, for the fields read
    records: list[tuple[str, dict[str, Any]]]  # (API id, logical name -> raw value)
    # logical name (or, for a blank setting, the setting's name) -> why
    not_read: dict[str, str] = field(default_factory=dict)


class _Settings:
    """The app's settings with AIRTABLE_SYNC_SOURCE forced to one source."""

    def __init__(self, base: Any, source: str) -> None:
        self._base = base
        self._source = source

    def __getattr__(self, name: str) -> Any:
        if name == "AIRTABLE_SYNC_SOURCE":
            return self._source
        return getattr(self._base, name)


def configs(settings: Any) -> dict[str, SyncConfig]:
    return {
        "direct": airtable_reader.build_config(_Settings(settings, SOURCE_AIRTABLE)),
        "middleware": airtable_reader.build_config(_Settings(settings, SOURCE_MIDDLEWARE)),
    }


def read_table(source: Any, config: SyncConfig, table: ResolvedTable) -> TableRead:
    """Every configured field the source lists, raw. Unlike a run, nothing
    fails on an empty field: the comparison shows it instead. A middleware
    403 for some fields reads the table once more without them."""
    spec = table.spec
    kinds = {f.name: f.kind for f in (*spec.required, *spec.optional)}
    listed = airtable_reader._call(config, table, "schema", lambda: source.field_names(table.table_id))
    columns: dict[str, str] = {}
    not_read: dict[str, str] = {}
    for setting in table.unconfigured:
        not_read[setting] = "setting blank"
    for logical, name in {**table.required, **table.optional}.items():
        if name in listed:
            columns[logical] = name
        else:
            not_read[logical] = "not in the table"
    fetch = lambda: source.records(table.table_id, list(columns.values()))  # noqa: E731
    try:
        raw = airtable_reader._call(config, table, "records", fetch)
    except FieldsNotAllowedError as exc:
        refused = [logical for logical, name in columns.items() if name in exc.fields]
        if not refused:
            raise
        for logical in refused:
            del columns[logical]
            not_read[logical] = "not allowed by the middleware"
        raw = airtable_reader._call(config, table, "records", fetch)
    records = [
        (rec["id"], {logical: (rec.get("fields") or {}).get(name) for logical, name in columns.items()})
        for rec in raw
    ]
    return TableRead(
        entity=spec.entity,
        label=spec.label,
        kinds={k: kinds[k] for k in columns},
        records=records,
        not_read=not_read,
    )


def read_side(source: Any, config: SyncConfig) -> dict[str, TableRead]:
    return {table.spec.entity: read_table(source, config, table) for table in config.tables}


# ---------------------------------------------------------
# Comparing
# ---------------------------------------------------------


def comparable(kind: str, raw: Any) -> Any:
    """The normalized value, in a form where equal means "the sync would
    see no change": multi-selects as sets, attachments by id."""
    value = normalize.normalize(kind, raw)
    if kind == "multi":
        return normalize.multi_key(value)
    if kind == "attachments":
        return tuple(a.get("id") for a in value)
    if isinstance(value, list):
        return tuple(value)
    return value


def shape(raw: Any) -> str:
    """A value's shape, never its content."""
    if raw is None or raw == [] or (isinstance(raw, str) and not raw.strip()):
        return "blank"
    if isinstance(raw, bool):
        return "checkbox"
    if isinstance(raw, (int, float)):
        return "number"
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if parts and all(REC_ID.match(p) for p in parts):
            return "text, record id" if len(parts) == 1 else f"text, {len(parts)} record ids"
        return "text"
    if isinstance(raw, list):
        if all(isinstance(v, str) and REC_ID.match(v.strip()) for v in raw):
            return f"list of {len(raw)} record id{'s' if len(raw) != 1 else ''}"
        if all(isinstance(v, dict) for v in raw):
            return f"list of {len(raw)} object{'s' if len(raw) != 1 else ''}"
        if all(isinstance(v, str) for v in raw):
            return f"list of {len(raw)} text{'s' if len(raw) != 1 else ''}"
        return f"list of {len(raw)}"
    if isinstance(raw, dict):
        return "object"
    return type(raw).__name__


def row_key(entity: str, kinds: dict[str, str], fields: dict[str, Any]) -> str | None:
    """How a row is matched across the sources: its Record ID, or for
    Program Roles (no Record ID of its own) the (employee, program) pair."""
    if entity == "program_roles":
        emp = normalize.text(fields.get("employee_record_id"))
        prog = normalize.text(fields.get("program_record_id"))
        return f"{emp}|{prog}" if emp and prog else None
    return normalize.text(fields.get("record_id"))


def _index(table: TableRead) -> tuple[dict[str, dict[str, Any]], list[str], int]:
    by_key: dict[str, dict[str, Any]] = {}
    counts: Counter[str] = Counter()
    blank = 0
    for _api_id, fields in table.records:
        key = row_key(table.entity, table.kinds, fields)
        if key is None:
            blank += 1
            continue
        counts[key] += 1
        by_key.setdefault(key, fields)
    return by_key, sorted(k for k, n in counts.items() if n > 1), blank


def compare_table(direct: TableRead, middleware: TableRead) -> dict:
    d_rows, d_dupes, d_blank = _index(direct)
    m_rows, m_dupes, m_blank = _index(middleware)
    shared = sorted(set(d_rows) & set(m_rows))
    both = [f for f in direct.kinds if f in middleware.kinds and f != "record_id"]
    fields: dict[str, dict] = {}
    for name in both:
        kind = direct.kinds[name]
        diffs = []
        for key in shared:
            d_raw, m_raw = d_rows[key].get(name), m_rows[key].get(name)
            if comparable(kind, d_raw) != comparable(kind, m_raw):
                diffs.append((key, d_raw, m_raw))
        if not diffs:
            continue
        entry: dict[str, Any] = {
            "rows": len(diffs),
            "shapes": Counter(f"{shape(d)} -> {shape(m)}" for _, d, m in diffs).most_common(),
        }
        if direct.entity in VALUES_SHOWN:
            entry["values"] = [
                (key, comparable(kind, d), comparable(kind, m)) for key, d, m in diffs
            ]
        fields[name] = entry
    own_id_mismatch = []
    if direct.entity != "program_roles":
        own_id_mismatch = sorted(
            api_id for api_id, f in middleware.records if normalize.text(f.get("record_id")) not in (None, api_id)
        )
    return {
        "label": direct.label,
        "counts": {"direct": len(direct.records), "middleware": len(middleware.records)},
        "only": {"direct": sorted(set(d_rows) - set(m_rows)), "middleware": sorted(set(m_rows) - set(d_rows))},
        "duplicates": {"direct": d_dupes, "middleware": m_dupes},
        "blank_keys": {"direct": d_blank, "middleware": m_blank},
        "matched": len(shared),
        "fields": fields,
        "read_one_side": {
            "direct": sorted(set(direct.kinds) - set(middleware.kinds)),
            "middleware": sorted(set(middleware.kinds) - set(direct.kinds)),
        },
        "not_read": {"direct": dict(direct.not_read), "middleware": dict(middleware.not_read)},
        "record_id_not_own_id": own_id_mismatch,
    }


def compare(direct: dict[str, TableRead], middleware: dict[str, TableRead]) -> dict[str, dict]:
    return {spec.entity: compare_table(direct[spec.entity], middleware[spec.entity]) for spec in TABLE_SPECS}


# ---------------------------------------------------------
# Printing
# ---------------------------------------------------------


def _capped(items: list, cap: int) -> tuple[list, int]:
    if cap <= 0 or len(items) <= cap:
        return items, 0
    return items[:cap], len(items) - cap


def _fmt(value: Any) -> str:
    if isinstance(value, (tuple, frozenset, set)):
        items = sorted(value, key=str) if not isinstance(value, tuple) else list(value)
        return "[" + ", ".join(str(v) for v in items) + "]"
    return "(blank)" if value is None else repr(value)


def format_report(report: dict[str, dict], cap: int = 20) -> list[str]:
    lines: list[str] = []
    clean = True
    for entity, t in report.items():
        lines.append("")
        lines.append(f"== {t['label']} ({entity})")
        c = t["counts"]
        lines.append(f"rows: direct {c['direct']}, middleware {c['middleware']}; matched {t['matched']}")
        for side in SIDES:
            ids = t["only"][side]
            if ids:
                clean = False
                shown, more = _capped(ids, cap)
                lines.append(f"only in {side}: {len(ids)}: " + ", ".join(shown) + (f" ... and {more} more" if more else ""))
            if t["duplicates"][side]:
                clean = False
                shown, more = _capped(t["duplicates"][side], cap)
                lines.append(f"more than once in {side}: " + ", ".join(shown) + (f" ... and {more} more" if more else ""))
            if t["blank_keys"][side]:
                clean = False
                lines.append(f"rows with no Record ID in {side}: {t['blank_keys'][side]}")
            if t["read_one_side"][side]:
                lines.append(f"read only from {side}: " + ", ".join(t["read_one_side"][side]))
            reasons: dict[str, list[str]] = {}
            for name, why in sorted(t["not_read"][side].items()):
                reasons.setdefault(why, []).append(name)
            for why, names in sorted(reasons.items()):
                lines.append(f"not read from {side} ({why}): " + ", ".join(names))
        if t["record_id_not_own_id"]:
            clean = False
            shown, more = _capped(t["record_id_not_own_id"], cap)
            lines.append(
                "middleware records whose Record ID is not their own id: "
                + ", ".join(shown) + (f" ... and {more} more" if more else "")
            )
        if not t["fields"]:
            lines.append("fields: no differences on matched rows")
        for name, f in t["fields"].items():
            clean = False
            note = f" ({NOTES[name]})" if name in NOTES else ""
            lines.append(f"field {name}: {f['rows']} of {t['matched']} rows differ{note}")
            for pair, n in f["shapes"][:5]:
                lines.append(f"    shape direct -> middleware: {pair}: {n}")
            if "values" in f:
                shown, more = _capped(f["values"], cap)
                for key, d, m in shown:
                    lines.append(f"    {key}: direct {_fmt(d)} | middleware {_fmt(m)}")
                if more:
                    lines.append(f"    ... and {more} more")
    lines.append("")
    lines.append("RESULT: no differences" if clean else "RESULT: differences found, explain each before the cutover")
    return lines


# ---------------------------------------------------------
# Main
# ---------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the direct Airtable read with the middleware's (read-only).")
    parser.add_argument("--examples", type=int, default=20, help="cap on each list of ids or values (0 = no cap)")
    parser.add_argument("--env-file", help="read settings from this file instead of .env (e.g. the local test env)")
    args = parser.parse_args(argv)

    from app.config import Settings, get_settings

    try:
        settings = Settings(_env_file=args.env_file) if args.env_file else get_settings()
        cfgs = configs(settings)
    except AirtableSyncConfigError as exc:
        print(f"Setting problem: {exc}", file=sys.stderr)
        return 1
    reads = {}
    for side in SIDES:
        print(f"reading {side}...", flush=True)
        try:
            reads[side] = read_side(airtable_reader.make_source(cfgs[side]), cfgs[side])
        except AirtableReadError as exc:
            print(f"The {side} read failed: {exc}", file=sys.stderr)
            return 2
    for line in format_report(compare(reads["direct"], reads["middleware"]), args.examples):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
