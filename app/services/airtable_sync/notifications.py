"""The sync's bell notifications (v1 plan §9.1, C3; plan v2 §12 phase 7).

  run_started    after the run row is committed (`SyncRunner.launch`): every
                 Hub Admin on `all`, minus the starter on a manual run
                 ("Manual Airtable sync started by <admin>")
  run_finished   after the run row is closed (`SyncRunner._finish`): every
                 Hub Admin on `all`, plus those on `failures` for a final
                 failure. The excerpt is the summary line ("Airtable sync
                 finished: 12 updated, 3 created, 5 conflicts, 4 warnings") or
                 "Airtable sync failed: <short error>"

Previews send none (C3), and neither do item resolutions. A start that 409s
never reaches `launch`, so it notifies nobody.

Each admin's "Receive run notifications" mode is read when each note is sent:
NULL (never chose) or `all` gets every note, `failures` only final failures,
`none` nothing. A final failure is a real run that did not succeed and has no
retry planned: a failed manual run, a scheduled first attempt with no retry
planned, or "failed after n attempts". So a `failures` admin misses a failure
if a planned retry never happens (schedule turned off, cron stopped, next slot
arrives first): accepted by the owner, 2026-11-06.

Retries (plan_airtable_sync_retries_interval §7): a scheduled attempt is a
run with `scheduled_slot` set, numbered by its rank among that slot's runs.
Attempts 2–3 send no start note. A failed attempt says "… failed (attempt n
of 3), retrying: …" when `scheduler.retry_outlook` plans a retry, "… failed
after n attempts: …" when it doesn't and n > 1, today's text when n = 1; a
success on attempt n > 1 says "finished on attempt n of 3". A scheduled
attempt or a manual run reaped by the tick gets the same end note
(`scheduler.tick`); a run reaped by a manual start still notifies nobody.
Runs without a slot (manual, previews, scheduled runs from before RI-1) read
as before.

Recipients come from `rbac_graph_service.hub_admin_user_ids`, the one seam
for "who is an admin" (it already skips soft-deleted users, v1 §11), not v1
§9.1's `edit_lock_service._admin_holder_emails`, which answers a different
question (which of these lock holders is an admin) on top of the same seam.

Both are ADVISORY, like the lock sweep: each reads the committed run row from
its own session, and any error is logged and swallowed, so a notification
can never fail, delay or roll back a run.

The rows are ordinary `notifications` rows with no thread and no component
(both NULL) and `link` set; the bell lists them through the same endpoints.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import AirtableSyncItemV2, AirtableSyncRunV2
from app.db_v2.models.notification import NOTIFICATION_CATEGORY_AIRTABLE_SYNC, NotificationV2
from app.db_v2.models.user import AIRTABLE_SYNC_NOTIFICATION_DEFAULT_MODE, UserV2
from app.services.thread_service import (
    NOTIFICATION_TYPE_AIRTABLE_SYNC_FINISHED,
    NOTIFICATION_TYPE_AIRTABLE_SYNC_STARTED,
)

logger = logging.getLogger(__name__)

# The Airtable Sync tab (v1 plan §10; built in phase 8).
LINK = "/admin/access-control/airtable-sync"
EXCERPT_MAX = 200  # notifications.excerpt is String(200)

# Who gets which note, by `users.airtable_sync_notifications_mode`.
MODES_FOR_EVERY_NOTE = ("all",)
MODES_FOR_FINAL_FAILURE = ("all", "failures")

# Item kinds counted as "conflicts" in the summary line: both sides changed
# (v1 M1). Every other open item is a "warning".
CONFLICT_KINDS = frozenset({"field_conflict", "assignment_conflict", "scope_name_conflict"})
# 2-way "Changed in the Hub" kinds (2-way plan §5.11, §7; raised in 2-way
# runs only): counted as "Hub changes", neither conflicts nor warnings. The
# frontend's labels.ts HUB_CHANGE_KINDS lists these and the later phases'.
HUB_CHANGE_KINDS = frozenset(
    {
        "scope_name_hub_changed",
        "scope_hub_added",
        "cluster_edge_hub_added",
        "cluster_edge_hub_removed",
        "assignment_hub_changed",  # 2W-7
        "assignment_hub_removed",  # 2W-7
        "assignment_hub_added",  # 2W-8
        "assignment_hub_moved",  # 2W-8
        "user_hub_added",  # a person made in the Hub (middleware plan §5.9)
    }
)

# summary.steps counts that make "created" and "updated". Per step, zero
# counts are omitted, so a missing key is 0.
CREATED_COUNTS = ("created",)
UPDATED_COUNTS = (
    "renamed",  # clusters / programs
    "edges_added",  # programs
    "fields_updated",  # users (one per field)
    # users: no_program_roles → Assign default; program_roles: the end-of-run
    # default check for people the sync created (default_check.py, MW7)
    "defaults_assigned",
    "replaced",  # program roles
    "adopted",  # program roles
    "removed",  # program roles (a remembered Remove)
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _clip(text: str, limit: int = EXCERPT_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def admin_recipients(
    db: Session, *, exclude_user_id: int | None = None, final_failure: bool = False
) -> list[str]:
    """The login email of every Hub Admin whose mode takes this note
    (soft-deleted ones are never in the set), minus `exclude_user_id`.
    `final_failure` says the note is one, which `failures` admins also get.
    NULL (never chose) must count as `all`, hence the coalesce.
    Normalized and de-duplicated, like the thread notifications'
    `recipient_email`."""
    from app.services.rbac_graph_service import hub_admin_user_ids

    ids = hub_admin_user_ids(db) - {exclude_user_id}
    if not ids:
        return []
    mode = func.coalesce(UserV2.airtable_sync_notifications_mode, AIRTABLE_SYNC_NOTIFICATION_DEFAULT_MODE)
    rows = (
        db.query(UserV2.work_email, UserV2.alias_email)
        .filter(
            UserV2.id.in_(ids),
            UserV2.not_deleted(),
            mode.in_(MODES_FOR_FINAL_FAILURE if final_failure else MODES_FOR_EVERY_NOTE),
        )
        .all()
    )
    emails = {(work or "").strip().lower() or (alias or "").strip().lower() for work, alias in rows}
    return sorted(e for e in emails if e)


def _starter(db: Session, run: AirtableSyncRunV2) -> tuple[str | None, str | None]:
    """(actor_email, actor_name): the starter, None for a scheduled run."""
    if run.trigger == "scheduled":
        return None, None
    name = None
    if run.started_by_user_id is not None:
        row = db.query(UserV2.name).filter(UserV2.id == run.started_by_user_id).first()
        if row is not None:
            name = (row[0] or "").strip() or None
    return run.started_by_email, name


def started_line(run: AirtableSyncRunV2, actor_name: str | None) -> str:
    if run.trigger == "scheduled":
        return "Scheduled Airtable sync started"
    return _clip(f"Manual Airtable sync started by {actor_name or run.started_by_email or 'an admin'}")


def _step_total(summary: dict | None, keys: tuple[str, ...]) -> int:
    steps = (summary or {}).get("steps") or {}
    return sum(int(counts.get(k) or 0) for counts in steps.values() if isinstance(counts, dict) for k in keys)


def _sent_part(summary: dict | None) -> str:
    """What the run sent to Airtable by itself (2-way plan §5.11, §5.17),
    each part only when above zero, so a 1-way note is unchanged."""
    parts = (
        ("additions_sent", "sent to Airtable"),
        ("additions_simulated", "sent to Airtable (simulated)"),
        ("additions_failed", "could not be sent"),
    )
    counted = [(_step_total(summary, (key,)), words) for key, words in parts]
    return "".join(f", {n} {words}" for n, words in counted if n)


def _roles_renamed(summary: dict | None) -> int:
    """Roles the run renamed after their Designation (its last step, kept
    outside `summary.steps`; plan_airtable_middleware §4.2 step 4)."""
    renames = (summary or {}).get("role_renames")
    return int(renames.get("roles_renamed") or 0) if isinstance(renames, dict) else 0


def _open_items(db: Session, run_id: int) -> tuple[int, int, int]:
    """(conflicts, warnings, Hub changes): the open items this run raised or
    refreshed."""
    kinds = (
        db.query(AirtableSyncItemV2.kind)
        .filter(AirtableSyncItemV2.status == "open", AirtableSyncItemV2.last_run_id == run_id)
        .all()
    )
    conflicts = sum(1 for (kind,) in kinds if kind in CONFLICT_KINDS)
    hub_changes = sum(1 for (kind,) in kinds if kind in HUB_CHANGE_KINDS)
    return conflicts, len(kinds) - conflicts - hub_changes, hub_changes


def attempt_number(db: Session, run: AirtableSyncRunV2) -> int | None:
    """The run's attempt number (1-based, by id among the runs with its
    slot); None for a run without a slot."""
    if run.scheduled_slot is None:
        return None
    from app.services.airtable_sync.runner import attempts_for_slot  # runner imports this module

    ids = [a.id for a in attempts_for_slot(db, run.scheduled_slot)]
    return ids.index(run.id) + 1 if run.id in ids else None


def _end_note(db: Session, run: AirtableSyncRunV2) -> tuple[str, bool]:
    """(excerpt, is it a final failure). One function, so both come from ONE
    `retry_outlook` result: a "retrying" note can never reach a `failures`
    admin, and a final-failure note can never miss one.

    v1 §5.1 step 4. A failure (or an interruption) is a `finished` with
    the failure text; the run's `error` is already short and secret-free.
    A scheduled attempt gets §7's retry wording."""
    from app.services.airtable_sync import scheduler  # scheduler → runner → notifications
    from app.services.airtable_sync.runner import as_utc

    n = attempt_number(db, run)
    if run.status != "succeeded":
        error = run.error or run.status
        # Judged as of the run's end: the notifier's own clock plays no part.
        if n is not None and scheduler.retry_outlook(db, run, as_utc(run.finished_at) or _utc_now()):
            return (
                _clip(f"Scheduled Airtable sync failed (attempt {n} of {scheduler.MAX_ATTEMPTS}), retrying: {error}"),
                False,
            )
        if n is not None and n > 1:
            return _clip(f"Scheduled Airtable sync failed after {n} attempts: {error}"), True
        return _clip(f"Airtable sync failed: {error}"), True
    conflicts, warnings, hub_changes = _open_items(db, run.id)
    head = "Airtable sync finished"
    if n is not None and n > 1:
        head = f"Airtable sync finished on attempt {n} of {scheduler.MAX_ATTEMPTS}"
    excerpt = _clip(
        f"{head}: {_step_total(run.summary, UPDATED_COUNTS) + _roles_renamed(run.summary)} updated, "
        f"{_step_total(run.summary, CREATED_COUNTS)} created, {conflicts} conflicts, {warnings} warnings"
        # Only when above zero (§5.11), so a 1-way note is unchanged.
        + (f", {hub_changes} Hub changes" if hub_changes else "")
        + _sent_part(run.summary)
    )
    return excerpt, False


def finished_line(db: Session, run: AirtableSyncRunV2) -> str:
    return _end_note(db, run)[0]


def _write(
    db: Session, kind: str, recipients: list[str], *, excerpt: str, actor: tuple[str | None, str | None]
) -> int:
    now = _utc_now()
    for email in recipients:
        db.add(
            NotificationV2(
                recipient_email=email,
                type=kind,
                category=NOTIFICATION_CATEGORY_AIRTABLE_SYNC,
                actor_email=actor[0],
                actor_name=actor[1],
                component_id=None,
                thread_id=None,
                excerpt=excerpt,
                link=LINK,
                created_at=now,
            )
        )
    db.commit()
    return len(recipients)


def _advisory(what: str, session_factory: Callable[[], Session], run_id: int, body: Callable[[Session, AirtableSyncRunV2], int]) -> int | None:
    """Run `body` on the committed run row in a fresh session. Returns the
    number of notifications written, 0 for a preview, None on an error
    (logged, never raised)."""
    db = session_factory()
    try:
        run = db.query(AirtableSyncRunV2).filter(AirtableSyncRunV2.id == run_id).first()
        if run is None or run.trigger == "preview":
            return 0
        return body(db, run)
    except Exception:
        logger.exception("Airtable sync run %s: could not send the %s notifications", run_id, what)
        try:
            db.rollback()
        except Exception:
            pass
        return None
    finally:
        db.close()


def run_started(session_factory: Callable[[], Session], run_id: int) -> int | None:
    def body(db: Session, run: AirtableSyncRunV2) -> int:
        n = attempt_number(db, run)
        if n is not None and n > 1:
            return 0  # a retry: the first attempt's start note stands (§7)
        actor = _starter(db, run)
        exclude = run.started_by_user_id if run.trigger == "manual" else None
        return _write(
            db,
            NOTIFICATION_TYPE_AIRTABLE_SYNC_STARTED,
            admin_recipients(db, exclude_user_id=exclude),
            excerpt=started_line(run, actor[1]),
            actor=actor,
        )

    return _advisory("start", session_factory, run_id, body)


def run_finished(session_factory: Callable[[], Session], run_id: int) -> int | None:
    def body(db: Session, run: AirtableSyncRunV2) -> int:
        excerpt, final_failure = _end_note(db, run)
        return _write(
            db,
            NOTIFICATION_TYPE_AIRTABLE_SYNC_FINISHED,
            admin_recipients(db, final_failure=final_failure),
            excerpt=excerpt,
            actor=_starter(db, run),
        )

    return _advisory("end", session_factory, run_id, body)


class SyncNotifier:
    """What the runner calls; tests replace it to count or to fail."""

    def started(self, session_factory: Callable[[], Session], run_id: int) -> Any:
        return run_started(session_factory, run_id)

    def finished(self, session_factory: Callable[[], Session], run_id: int) -> Any:
        return run_finished(session_factory, run_id)
