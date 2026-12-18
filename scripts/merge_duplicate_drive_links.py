"""Merge External Resources rows that are spellings of one Google file or folder.

Hub component saves now register one canonical key per Google resource (see
``_google_canonical_url`` in app/services/content_link_registry.py). Rows stored
before that change may hold different spellings of the same file, each with its
own administrator decision and vectors. This script finds those collisions.

Dry run is the default: it only reads and prints a plan. ``--apply`` performs
the merge in one transaction, after locking the rows and re-planning:

* Survivor rule, first difference wins: has an administrator decision
  (``reviewed_at`` set); is ingested; oldest ``created_at``; lowest id.
* ``component_link_map`` rows of the losers are moved to the survivor; a pair
  the survivor already has is dropped instead, so no duplicate pair is created.
* Losers get ``deleted = TRUE`` (never a hard delete) and, when one holds the
  canonical key, its key becomes ``<old key>#hub-merged-into-<survivor id>`` so
  the survivor can take the canonical key. The worker's normal delete flow then
  removes the losers' vectors and rows. A Drive folder loser's folder children
  are tombstoned by the existing ``external_folder_parent_changed`` trigger.
* Decisions: if the reviewed rows disagree (one enabled, one disabled), the
  survivor gets the more restrictive decision, ingestion off (reviewed), and the
  group is reported as NEEDS REVIEW so an administrator re-decides. Enabled is
  never picked silently. Agreeing decisions are kept as they are.
* Each merge writes ``content_link_events`` rows (source ``admin``, which the
  worker daily metrics ignore) on the survivor and every loser.

Worker folder children (``folder_parent_id`` set or ``#hub-folder-`` keys) are
never grouped: they intentionally stay separate from directly linked files.
Deleted rows are not merged; a deleted row that holds the canonical key is
re-keyed the same way as a loser. The report prints link ids, canonical Google
keys (which contain only the Google ID), and flags; never authored URLs.

Usage (dry run, then apply against a reviewed target):
  python -m scripts.merge_duplicate_drive_links --expected-host <host> --expected-database <db>
  python -m scripts.merge_duplicate_drive_links --expected-host <host> --expected-database <db> \
      --apply --actor-email <administrator email>
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.content_link_registry import canonical_registry_key  # noqa: E402

MERGED_MARKER = "#hub-merged-into-"


@dataclass
class MergePlan:
    canonical_key: str
    survivor_id: int
    loser_ids: list[int]
    # Rows (losers or already deleted rows) whose key must be retired so the
    # survivor can hold the canonical key: id -> new key.
    retire_keys: dict[int, str] = field(default_factory=dict)
    survivor_rekey: bool = False
    # (component_id, loser_id) pairs moved to the survivor / dropped as duplicates.
    repoint: list[tuple[int, int]] = field(default_factory=list)
    drop: list[tuple[int, int]] = field(default_factory=list)
    # Reviewed rows only: link id -> ingestion_enabled.
    decisions: dict[int, bool] = field(default_factory=dict)
    decision_conflict: bool = False
    # None keeps the survivor's decision; False turns ingestion off (reviewed).
    survivor_ingestion_enabled: bool | None = None


def _created_sort(value: Any) -> tuple[int, float]:
    if isinstance(value, datetime):
        return (0, value.timestamp())
    return (1, 0.0)


def _survivor_rank(row: Mapping[str, Any]) -> tuple:
    return (
        row.get("reviewed_at") is None,
        not bool(row.get("ingested")),
        _created_sort(row.get("created_at")),
        int(row["id"]),
    )


def _is_folder_child(row: Mapping[str, Any]) -> bool:
    return row.get("folder_parent_id") is not None


def plan_merges(rows: Iterable[Mapping[str, Any]], maps: Iterable[tuple[int, int]]) -> list[MergePlan]:
    """Pure planning: rows are content_links dicts, maps are (component_id, link_id).

    Row keys used: id, normalized_url, folder_parent_id, deleted, reviewed_at,
    ingestion_enabled, ingested, created_at.
    """
    groups: dict[str, list[Mapping[str, Any]]] = {}
    holders: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        stored = str(row["normalized_url"])
        if _is_folder_child(row):
            continue
        key = canonical_registry_key(stored)
        if key is None:
            continue
        if stored == key:
            holders[key] = row
        if not row.get("deleted"):
            groups.setdefault(key, []).append(row)

    components_by_link: dict[int, set[int]] = {}
    for component_id, link_id in maps:
        components_by_link.setdefault(int(link_id), set()).add(int(component_id))

    plans: list[MergePlan] = []
    for key in sorted(groups):
        members = groups[key]
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_survivor_rank)
        survivor, losers = ordered[0], ordered[1:]
        survivor_id = int(survivor["id"])
        plan = MergePlan(canonical_key=key, survivor_id=survivor_id, loser_ids=[int(row["id"]) for row in losers])

        holder = holders.get(key)
        if holder is not None and int(holder["id"]) != survivor_id:
            plan.retire_keys[int(holder["id"])] = f"{holder['normalized_url']}{MERGED_MARKER}{survivor_id}"
        plan.survivor_rekey = str(survivor["normalized_url"]) != key

        survivor_components = set(components_by_link.get(survivor_id, set()))
        for loser in losers:
            loser_id = int(loser["id"])
            for component_id in sorted(components_by_link.get(loser_id, set())):
                if component_id in survivor_components:
                    plan.drop.append((component_id, loser_id))
                else:
                    plan.repoint.append((component_id, loser_id))
                    survivor_components.add(component_id)

        plan.decisions = {
            int(row["id"]): bool(row.get("ingestion_enabled"))
            for row in ordered if row.get("reviewed_at") is not None
        }
        plan.decision_conflict = len(set(plan.decisions.values())) > 1
        if plan.decision_conflict:
            plan.survivor_ingestion_enabled = False
        plans.append(plan)
    return plans


def format_report(plans: list[MergePlan], *, applied: bool) -> str:
    if not plans:
        return "No duplicate Google links found."
    lines = [f"{'Merged' if applied else 'Planned merges (dry run)'}: {len(plans)} group(s)."]
    for plan in plans:
        decisions = ", ".join(
            f"#{link_id}={'enabled' if enabled else 'disabled'}" for link_id, enabled in plan.decisions.items()
        ) or "none reviewed"
        lines.append(f"- {plan.canonical_key}")
        lines.append(f"    survivor #{plan.survivor_id}; losers (soft-deleted) {', '.join(f'#{i}' for i in plan.loser_ids)}")
        lines.append(f"    decisions: {decisions}")
        if plan.decision_conflict:
            lines.append("    NEEDS REVIEW: conflicting decisions; survivor set to ingestion off (more restrictive)")
        lines.append(
            f"    component maps: {len(plan.repoint)} moved, {len(plan.drop)} duplicate pair(s) dropped"
        )
        if plan.retire_keys:
            lines.append(f"    retired keys on {', '.join(f'#{i}' for i in sorted(plan.retire_keys))}")
        if plan.survivor_rekey:
            lines.append("    survivor key updated to the canonical key")
    return "\n".join(lines)


_ROW_QUERY = """
    SELECT id, normalized_url, folder_parent_id, deleted, reviewed_at, ingestion_enabled, ingested, created_at
    FROM content_links
    WHERE (normalized_url LIKE 'http%://drive.google.com/%' OR normalized_url LIKE 'http%://www.drive.google.com/%'
           OR normalized_url LIKE 'http%://docs.google.com/%')
"""


def _load(connection, *, lock: bool) -> tuple[list[dict[str, Any]], list[tuple[int, int]]]:
    from sqlalchemy import text

    rows = [dict(row) for row in connection.execute(
        text(_ROW_QUERY + (" ORDER BY id FOR UPDATE" if lock else " ORDER BY id"))
    ).mappings().all()]
    ids = [row["id"] for row in rows]
    if not ids:
        return rows, []
    maps = [
        (int(component_id), int(link_id))
        for component_id, link_id in connection.execute(
            text("SELECT component_id, link_id FROM component_link_map WHERE link_id = ANY(:ids)"), {"ids": ids}
        ).all()
    ]
    return rows, maps


def _apply(connection, plans: list[MergePlan], *, environment: str, actor_email: str | None) -> None:
    from sqlalchemy import text

    def event(link_id: int, action: str, reason: str) -> None:
        connection.execute(text(
            "INSERT INTO content_link_events (link_id, source, action, actor_email, reason, environment) "
            "VALUES (:id, 'admin', :action, :email, :reason, :environment)"
        ), {"id": link_id, "action": action, "email": actor_email, "reason": reason, "environment": environment})

    for plan in plans:
        for component_id, loser_id in plan.drop:
            connection.execute(text(
                "DELETE FROM component_link_map WHERE component_id = :c AND link_id = :l"
            ), {"c": component_id, "l": loser_id})
        for component_id, loser_id in plan.repoint:
            connection.execute(text(
                "UPDATE component_link_map SET link_id = :s WHERE component_id = :c AND link_id = :l"
            ), {"s": plan.survivor_id, "c": component_id, "l": loser_id})
        for link_id, new_key in plan.retire_keys.items():
            connection.execute(text(
                "UPDATE content_links SET normalized_url = :key, updated_at = clock_timestamp() WHERE id = :id"
            ), {"key": new_key, "id": link_id})
        if plan.loser_ids:
            connection.execute(text(
                "UPDATE content_links SET deleted = TRUE, deleted_at = COALESCE(deleted_at, NOW()), "
                "acl_refresh_required = TRUE, updated_at = clock_timestamp() WHERE id = ANY(:ids)"
            ), {"ids": plan.loser_ids})
        survivor_sets = ["acl_refresh_required = TRUE", "updated_at = clock_timestamp()"]
        params: dict[str, Any] = {"id": plan.survivor_id}
        if plan.survivor_rekey:
            survivor_sets.append("normalized_url = :key")
            params["key"] = plan.canonical_key
        if plan.survivor_ingestion_enabled is False:
            survivor_sets += ["ingestion_enabled = FALSE", "reviewed_at = NOW()"]
        connection.execute(text(f"UPDATE content_links SET {', '.join(survivor_sets)} WHERE id = :id"), params)

        losers = ", ".join(f"#{i}" for i in plan.loser_ids)
        reason = f"Merged duplicate spellings of one Google resource: {losers}."
        if plan.decision_conflict:
            reason += " Conflicting decisions; ingestion turned off pending administrator review."
        event(plan.survivor_id, "merged_duplicate_links", reason)
        for loser_id in plan.loser_ids:
            event(loser_id, "merged_into_link", f"Merged into #{plan.survivor_id}; removed by the worker's delete flow.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Merge duplicate Google Drive/Docs External Resources rows.")
    parser.add_argument("--expected-host", required=True)
    parser.add_argument("--expected-database", required=True)
    parser.add_argument("--apply", action="store_true", help="Perform the merge. Without it, only print the plan.")
    parser.add_argument("--actor-email", help="Administrator recorded on the audit events (with --apply).")
    args = parser.parse_args(argv)

    from sqlalchemy import text

    from app.config import get_settings
    from app.db_v2.database import engine_v2

    environment = get_settings().hub_environment
    if environment not in {"local", "sandbox", "production"}:
        parser.error("Configure HUB_ENVIRONMENT before running this script.")
    if (engine_v2.url.host, engine_v2.url.database) != (args.expected_host, args.expected_database):
        parser.error("Configured database differs from the reviewed target.")
    if args.apply and not args.actor_email:
        parser.error("--apply requires --actor-email for the audit trail.")

    if not args.apply:
        with engine_v2.connect() as connection:
            rows, maps = _load(connection, lock=False)
        print(format_report(plan_merges(rows, maps), applied=False))
        print("Dry run only. Re-run with --apply --actor-email <email> to merge.")
        return 0

    with engine_v2.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(341027651, 2)"))
        control = connection.execute(text(
            "SELECT environment FROM external_worker_control WHERE singleton"
        )).scalar_one_or_none()
        if control != environment:
            raise SystemExit("Database belongs to a different Worker environment. Nothing was changed.")
        rows, maps = _load(connection, lock=True)
        plans = plan_merges(rows, maps)
        _apply(connection, plans, environment=environment, actor_email=args.actor_email)
    print(format_report(plans, applied=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
