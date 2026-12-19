"""Read side of the sync's runs (v1 plan §7, plan v2 §9): run history, one
run, a run's log (keyset-paginated), the answers admins gave
(plan_airtable_answer_history) and the tab's status payload. Read-only
apart from `status_payload`, which may create the settings row."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, aliased

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncLogV2, AirtableSyncRunV2
from app.services.airtable_sync import airtable_reader, airtable_writer, bulk_jobs, sent_markers, settings_service
from app.services.airtable_sync.runner import as_utc, is_stale, last_succeeded_summary, running_run, slot_utc
from app.services.airtable_sync.scheduler import MAX_ATTEMPTS


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def slot_attempts(db: Session, runs: list[AirtableSyncRunV2]) -> dict[datetime, list[int]]:
    """The run ids at each slot among `runs`, oldest first: one query for a
    whole page (plan_airtable_sync_retries_interval §3.6)."""
    slots = {slot_utc(r.scheduled_slot) for r in runs if r.scheduled_slot is not None}
    if not slots:
        return {}
    found: dict[datetime, list[int]] = {}
    rows = (
        db.query(AirtableSyncRunV2.id, AirtableSyncRunV2.scheduled_slot)
        .filter(AirtableSyncRunV2.scheduled_slot.in_(sorted(slots)))
        .order_by(AirtableSyncRunV2.id)
        .all()
    )
    for run_id, slot in rows:
        found.setdefault(slot_utc(slot), []).append(run_id)
    return found


def serialize_run(
    run: AirtableSyncRunV2, now: datetime | None = None, attempts: dict[datetime, list[int]] | None = None
) -> dict:
    """`attempts`: `slot_attempts` over a page that includes `run`."""
    slot = slot_utc(run.scheduled_slot) if run.scheduled_slot is not None else None
    ids = (attempts or {}).get(slot, []) if slot is not None else []
    return {
        "id": run.id,
        "steps": list(run.steps or []),
        "trigger": run.trigger,
        "preview": run.trigger == "preview",
        "status": run.status,
        "started_by_user_id": run.started_by_user_id,
        "started_by_email": run.started_by_email,
        "started_at": as_utc(run.started_at),
        "finished_at": as_utc(run.finished_at),
        "heartbeat_at": as_utc(run.heartbeat_at),
        # A `running` row with no heartbeat for 5 minutes: its thread is
        # gone; the next start will mark it interrupted.
        "stale": is_stale(run, now),
        "summary": run.summary,
        "error": run.error,
        "scheduled_slot": slot,
        "attempt": ids.index(run.id) + 1 if run.id in ids else None,
        "attempts": len(ids) if slot is not None else None,
        "max_attempts": MAX_ATTEMPTS if slot is not None else None,
        # The mode at the run's start; null on runs from before (= 1-way).
        "sync_mode": run.sync_mode,
    }


def serialize_one_run(db: Session, run: AirtableSyncRunV2, now: datetime | None = None) -> dict:
    return serialize_run(run, now, slot_attempts(db, [run]))


def list_runs(db: Session, limit: int) -> list[dict]:
    now = _utc_now()
    rows = (
        db.query(AirtableSyncRunV2)
        .order_by(AirtableSyncRunV2.started_at.desc(), AirtableSyncRunV2.id.desc())
        .limit(limit)
        .all()
    )
    attempts = slot_attempts(db, rows)
    return [serialize_run(r, now, attempts) for r in rows]


def get_run(db: Session, run_id: int) -> AirtableSyncRunV2 | None:
    return db.get(AirtableSyncRunV2, run_id)


def _serialize_log(row: AirtableSyncLogV2) -> dict:
    return {
        "id": row.id,
        "run_id": row.run_id,
        "resolution_item_id": row.resolution_item_id,
        "entity": row.entity,
        "airtable_record_id": row.airtable_record_id,
        "hub_id": row.hub_id,
        "subject": row.subject,
        "action": row.action,
        "field": row.field,
        "old_value": row.old_value,
        "new_value": row.new_value,
        "actor_email": row.actor_email,
        "created_at": as_utc(row.created_at),
    }


def _like_pattern(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def list_log(
    db: Session,
    run_id: int,
    *,
    entity: str | None,
    action: str | None,
    q: str | None,
    cursor: int | None,
    limit: int,
) -> dict:
    """A run's log in the order it was written (id ascending), `limit` at a
    time. `next_cursor` is the last id returned when more rows follow; pass
    it back as `cursor`. `q` matches, case-insensitively, the subject, the
    Airtable record id, the field and both values."""
    query = db.query(AirtableSyncLogV2).filter(AirtableSyncLogV2.run_id == run_id)
    if entity:
        query = query.filter(AirtableSyncLogV2.entity == entity)
    if action:
        query = query.filter(AirtableSyncLogV2.action == action)
    if q and q.strip():
        pattern = _like_pattern(q.strip())
        query = query.filter(
            or_(
                *(
                    column.ilike(pattern, escape="\\")
                    for column in (
                        AirtableSyncLogV2.subject,
                        AirtableSyncLogV2.airtable_record_id,
                        AirtableSyncLogV2.field,
                        AirtableSyncLogV2.old_value,
                        AirtableSyncLogV2.new_value,
                    )
                )
            )
        )
    if cursor is not None:
        query = query.filter(AirtableSyncLogV2.id > cursor)
    rows = query.order_by(AirtableSyncLogV2.id.asc()).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "entries": [_serialize_log(r) for r in rows],
        "next_cursor": rows[-1].id if more and rows else None,
    }


# ---------------------------------------------------------
# The answer history (plan_airtable_answer_history §4)
# ---------------------------------------------------------

ANSWERED_ACTION = "item_resolved"
WRITTEN_ACTION = "airtable_written"
ACCEPT_HUB = "accept_hub"
# Clicks that were rolled back although Airtable changed, or may have (§5).
UNFINISHED = {
    sent_markers.ACTION_OUTCOME_UNKNOWN: "unclear",
    sent_markers.ACTION_UNCONFIRMED: "unconfirmed",
    sent_markers.ACTION_PARTIAL: "partial",
}


def _json_object(text: str | None) -> dict | None:
    """A log value that holds a JSON object, or None. Never an error: one
    odd row must not hide the others."""
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _serialize_answer(row: AirtableSyncLogV2, item: AirtableSyncItemV2 | None) -> dict:
    result = UNFINISHED.get(row.action, "answered")
    answered = result == "answered"
    outcome = _json_object(row.new_value)
    choice = ACCEPT_HUB  # only Accept Hub writes to Airtable
    if answered:
        logged = (outcome or {}).get("choice")
        choice = item.resolution if item is not None else logged if isinstance(logged, str) else None
        if outcome is not None:
            outcome = {k: v for k, v in outcome.items() if k not in ("choice", "data")}
    return {
        "id": row.id,
        "created_at": as_utc(row.created_at),
        "user_email": row.actor_email,
        "result": result,
        "choice": choice,
        "outcome": outcome,
        "item_id": row.resolution_item_id,
        "entity": row.entity,
        "airtable_record_id": row.airtable_record_id,
        "subject": row.subject,
        "kind": item.kind if item is not None else row.field if answered else None,
        "field": (item.field or None) if item is not None else None,
        # An unfinished click's item stays open: a later run may refresh its
        # payload, and it saved no data (the item may have been answered since).
        "payload": item.payload if item is not None and answered else None,
        "resolution_data": item.resolution_data if item is not None and answered else None,
    }


def list_answers(
    db: Session,
    *,
    user: str | None,
    choice: str | None,
    sent_only: bool,
    q: str | None,
    cursor: int | None,
    limit: int,
) -> dict:
    """What admins answered, newest first, `limit` at a time; `next_cursor`
    is passed back as `cursor` (older than that id).

    One `item_resolved` row is one answer: `resolve_item` writes exactly one,
    and an answered item is never reopened (items.py), so its item still holds
    what the admin saw. Items a run closed have none. Plus the clicks of
    `UNFINISHED`. `sent_only` keeps what wrote to Airtable for real, those
    included. `users` (first page only) is everyone in the history, whatever
    the filters."""
    log, item = AirtableSyncLogV2, AirtableSyncItemV2
    unfinished = log.action.in_(tuple(UNFINISHED))
    history = and_(log.run_id.is_(None), or_(log.action == ANSWERED_ACTION, unfinished))
    query = db.query(log, item).outerjoin(item, item.id == log.resolution_item_id).filter(history)
    if user and user.strip():
        query = query.filter(func.lower(log.actor_email) == user.strip().lower())
    if choice:
        chosen = and_(log.action == ANSWERED_ACTION, item.resolution == choice)
        query = query.filter(or_(chosen, unfinished) if choice == ACCEPT_HUB else chosen)
    if sent_only:
        sent = aliased(log)
        wrote = (
            db.query(sent.id)
            .filter(sent.run_id.is_(None), sent.resolution_item_id == log.resolution_item_id, sent.action == WRITTEN_ACTION)
            .exists()
        )
        query = query.filter(or_(wrote, unfinished))
    if q and q.strip():
        pattern = _like_pattern(q.strip())
        query = query.filter(
            or_(*(column.ilike(pattern, escape="\\") for column in (log.subject, log.airtable_record_id, log.actor_email)))
        )
    if cursor is not None:
        query = query.filter(log.id < cursor)
    rows = query.order_by(log.id.desc()).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    users = None
    if cursor is None:
        emails = db.query(log.actor_email).filter(history, log.actor_email.isnot(None)).distinct()
        users = sorted(email for (email,) in emails)
    return {
        "entries": [_serialize_answer(row, answered) for row, answered in rows],
        "next_cursor": rows[-1][0].id if more and rows else None,
        "users": users,
    }


def open_item_counts(db: Session) -> dict[str, int]:
    rows = (
        db.query(AirtableSyncItemV2.kind, func.count(AirtableSyncItemV2.id))
        .filter(AirtableSyncItemV2.status == "open")
        .group_by(AirtableSyncItemV2.kind)
        .all()
    )
    return {kind: count for kind, count in rows}


def designations_in_use(db: Session, mapped: list[str]) -> list[str]:
    """The mapping screen's Designations in middleware mode until the
    middleware lists the options (plan §3.5, A-c): `mapped` plus the ones the
    newest succeeded run read (`summary["designations"]`), one per
    case-insensitive name (a mapping's spelling first), sorted."""
    seen: dict[str, str] = {}
    last = last_succeeded_summary(db, "designations")
    for value in [*mapped, *(last if isinstance(last, list) else [])]:
        if isinstance(value, str) and value.strip():
            seen.setdefault(settings_service.normalize_designation(value), value.strip())
    return sorted(seen.values(), key=str.casefold)


def _config_error(settings: Any) -> str | None:
    try:
        airtable_reader.build_config(settings)
    except airtable_reader.AirtableSyncConfigError as exc:
        return str(exc)
    return None


def _two_way_source_error(db: Session, settings: Any) -> str | None:
    """2-way switched on while the sync does not read through the
    middleware (the direct source, or a source that can't be read)."""
    row = settings_service.get_settings_row(db)
    if (row.sync_mode or settings_service.DEFAULT_SYNC_MODE) != "two_way":
        return None
    return airtable_reader.two_way_source_problem(settings)


def status_payload(db: Session, settings: Any) -> dict:
    """What the tab polls: the schedule, the running run (if any), the last
    finished run, open items by kind, the current and last background bulk
    answer, and whether the sync's settings are complete (checked locally;
    Airtable is not called)."""
    now = _utc_now()
    current = running_run(db)
    last = (
        db.query(AirtableSyncRunV2)
        .filter(AirtableSyncRunV2.status != "running")
        .order_by(AirtableSyncRunV2.started_at.desc(), AirtableSyncRunV2.id.desc())
        .first()
    )
    attempts = slot_attempts(db, [r for r in (current, last) if r is not None])
    counts = open_item_counts(db)
    job = bulk_jobs.running_job(db)
    last_job = bulk_jobs.last_finished_job(db)
    return {
        "current_bulk_job": bulk_jobs.serialize_job(job, now) if job else None,
        "last_bulk_job": bulk_jobs.serialize_job(last_job, now) if last_job else None,
        "settings": settings_service.serialize_settings(settings_service.get_settings_row(db), now),
        "config_error": _config_error(settings) or _two_way_source_error(db, settings),
        "current_run": serialize_run(current, now, attempts) if current else None,
        "last_run": serialize_run(last, now, attempts) if last else None,
        "open_items": counts,
        "open_items_total": sum(counts.values()),
        # Per table, whether Accept Hub really writes ("live") or only logs
        # what it would write ("simulated"): the server switches (2-way plan
        # §5.2, D4), read from settings like the config check.
        "writeback": airtable_writer.write_modes(settings),
        # The environment's write switch for the middleware, and per table
        # why its writes are simulated ("environment_switch" /
        # "table_switch"; None when live).
        "middleware_writes": "on" if airtable_writer.middleware_writes_on(settings) else "off",
        "writeback_simulated_reason": airtable_writer.simulated_reasons(settings),
    }
