"""
Read-only audit for scope types, in the database referenced by
DATABASE_URL_V2 / PG_V2_* env vars (AI Docs/plan_scope_types_revert_2026-11-20.md,
step R-2; decisions R6, R7, R10, R11). Writes nothing, calls no Airtable API.

It lists:

  1. Scope edges that break the type rules (R10). Refused for NEW edges since
     R-2: Cluster -> Cluster, Program -> Program, Program -> Cluster. Existing
     ones stay until an admin removes them by hand (R11); this is the list.
  2. Plain scopes (type NULL, no Record ID) named like an Airtable record in
     airtable_sync_records (trimmed, case-insensitive, as the sync compares).
     The next sync run holds each of those records as `scope_name_taken`
     (R7) instead of linking the scope, until the Hub scope is renamed.
  3. Plain scopes (type NULL) WITH a Record ID (set by hand): the next run
     still links them by Record ID and gives them that table's type (plan §6).
  4. Scopes with no Origin: the origin migration (scripts/migrate_scope_origin.py)
     has not run yet, or an older backend created them after it did.

The records read in 2 are the sync's own copies (`latest_airtable`), not
Airtable.

Runs inside a READ ONLY transaction that is rolled back.

Run from renphil-hub-backend/, with the venv python:

  PYTHONPATH=. ./.venv/Scripts/python.exe -m scripts.audit_scope_types
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session, aliased

from app.db_v2.models.airtable_sync import AirtableSyncRecordV2
from app.db_v2.models.scope import ScopeEdgeV2, ScopeV2
from app.services.rbac_graph_service import scope_edge_type_allowed

# The sync's own comparison (scopes_step.name_key), repeated here so this
# script imports nothing from the sync.
SCOPE_ENTITIES = ("cluster", "program")


def name_key(name: str | None) -> str:
    return (name or "").strip().casefold()


def bad_edges(db: Session) -> list[dict]:
    parent, child = aliased(ScopeV2), aliased(ScopeV2)
    rows = (
        db.query(ScopeEdgeV2.id, ScopeEdgeV2.source, parent.id, parent.name, parent.type, child.id, child.name, child.type)
        .join(parent, parent.id == ScopeEdgeV2.parent_scope_id)
        .join(child, child.id == ScopeEdgeV2.child_scope_id)
        .filter(parent.type.isnot(None), child.type.isnot(None))
        .order_by(ScopeEdgeV2.id)
        .all()
    )
    return [
        {
            "edge_id": eid,
            "source": source,
            "parent": {"id": pid, "name": pname, "type": ptype},
            "child": {"id": cid, "name": cname, "type": ctype},
        }
        for eid, source, pid, pname, ptype, cid, cname, ctype in rows
        if not scope_edge_type_allowed(ptype, ctype)
    ]


def plain_scopes_named_like_records(db: Session) -> list[dict]:
    plain: dict[str, list[tuple[int, str]]] = {}
    for sid, sname in db.query(ScopeV2.id, ScopeV2.name).filter(
        ScopeV2.type.is_(None), ScopeV2.airtable_record_id.is_(None)
    ):
        plain.setdefault(name_key(sname), []).append((sid, sname))
    out = []
    records = (
        db.query(AirtableSyncRecordV2.entity, AirtableSyncRecordV2.airtable_record_id, AirtableSyncRecordV2.latest_airtable)
        .filter(AirtableSyncRecordV2.entity.in_(SCOPE_ENTITIES))
        .order_by(AirtableSyncRecordV2.entity, AirtableSyncRecordV2.airtable_record_id)
    )
    for entity, rid, latest in records:
        rname = (latest or {}).get("name") if isinstance(latest, dict) else None
        if not rname:
            continue
        for sid, sname in plain.get(name_key(rname), ()):
            out.append({"scope_id": sid, "scope_name": sname, "entity": entity, "airtable_record_id": rid, "record_name": rname})
    return out


def plain_scopes_with_record_id(db: Session) -> list[dict]:
    rows = (
        db.query(ScopeV2.id, ScopeV2.name, ScopeV2.airtable_record_id)
        .filter(ScopeV2.type.is_(None), ScopeV2.airtable_record_id.isnot(None))
        .order_by(ScopeV2.id)
        .all()
    )
    return [{"scope_id": sid, "name": name, "airtable_record_id": rid} for sid, name, rid in rows]


def scopes_without_origin(db: Session) -> list[dict]:
    rows = db.query(ScopeV2.id, ScopeV2.name, ScopeV2.airtable_record_id).filter(ScopeV2.origin.is_(None)).order_by(ScopeV2.id).all()
    return [{"scope_id": sid, "name": name, "linked": rid is not None} for sid, name, rid in rows]


def audit(db: Session) -> dict[str, list[dict]]:
    return {
        "bad_edges": bad_edges(db),
        "plain_scopes_named_like_records": plain_scopes_named_like_records(db),
        "plain_scopes_with_record_id": plain_scopes_with_record_id(db),
        "scopes_without_origin": scopes_without_origin(db),
    }


def _label(scope: dict) -> str:
    return f"{scope['name']!r} (id {scope['id']}, {scope['type']})"


def print_report(report: dict[str, list[dict]]) -> None:
    edges = report["bad_edges"]
    print(f"\n[1] scope edges breaking the type rules: {len(edges)}")
    for e in edges:
        print(f"    edge {e['edge_id']} ({e['source']}): {_label(e['parent'])} contains {_label(e['child'])}")
    if edges:
        print("    Remove each by hand (Access Management graph, or DELETE /v2/rbac/scopes/{parent}/children/{child}).")

    held = report["plain_scopes_named_like_records"]
    print(f"\n[2] plain scopes named like an Airtable record (the sync will hold the record): {len(held)}")
    for h in held:
        print(
            f"    scope {h['scope_name']!r} (id {h['scope_id']}) vs {h['entity']} "
            f"{h['record_name']!r} (Record ID {h['airtable_record_id']})"
        )

    hand = report["plain_scopes_with_record_id"]
    print(f"\n[3] plain scopes with a Record ID (the sync links them by Record ID and types them): {len(hand)}")
    for h in hand:
        print(f"    {h['name']!r} (id {h['scope_id']}), Record ID {h['airtable_record_id']}")

    missing = report["scopes_without_origin"]
    print(f"\n[4] scopes with no Origin: {len(missing)}")
    for m in missing[:50]:
        print(f"    {m['name']!r} (id {m['scope_id']}){' linked' if m['linked'] else ''}")
    if len(missing) > 50:
        print(f"    ... and {len(missing) - 50} more")
    if missing:
        print("    Run scripts/migrate_scope_origin.py.")


def main() -> None:
    from app.db_v2.database import SessionLocalV2, engine_v2

    print("=" * 70)
    print("READ ONLY: scope types audit, nothing is written")
    print("=" * 70)
    host = (engine_v2.url.host or "").split(".")[0]
    print(f"Target host: {host or '(none)'}  database: {engine_v2.url.database}")

    db = SessionLocalV2()
    try:
        if engine_v2.dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
        print_report(audit(db))
    finally:
        db.rollback()
        db.close()


if __name__ == "__main__":
    main()
