"""The sync's admin-edited configuration
(AI Docs/plan_airtable_sync_v2_2026-10-21.md §3.4 A2, §9; v1 plan §3.2, §7):

  - the schedule (the single `airtable_sync_settings` row)
  - the sync mode and the two review settings (same row, own endpoint)
  - the Program Roles "Designation" → Hub role mapping
  - each admin's own "Receive run notifications" choice

Flushes, never commits; the router owns the transaction.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import (
    DEFAULT_SYNC_MODE,
    DESIGNATION_ACTIONS,
    FREQUENCIES,
    INTERVAL_MINUTES,
    SYNC_MODES,
    AirtableDesignationMappingV2,
    AirtableSyncSettingsV2,
)
from app.db_v2.models.role import RoleV2
from app.db_v2.models.user import AIRTABLE_SYNC_NOTIFICATION_DEFAULT_MODE, UserV2
from app.services.rbac_assignment_service import HUB_ADMIN_ROLE_KEY

SETTINGS_ROW_ID = 1


class AirtableSyncError(Exception):
    """A request that collides with a sync rule. The router turns it into a
    409 `{"code", "message", ...details}`, the same shape as RbacGraphError."""

    def __init__(self, code: str, message: str, **details) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        # What must be kept although the answer is rolled back: a fact about
        # Airtable (2W-8: the row a move created before its delete failed).
        # The router calls it after its rollback and commits.
        self.after_rollback: Callable[[Session], None] | None = None
        # Set by the middleware writer on a change or delete that failed but
        # may be in Airtable all the same: {target, row_id, cause, status?}.
        # For the answer history; never part of the answer to the browser.
        self.may_be_applied: dict | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_designation(value: str) -> str:
    """How two Designations are compared: trimmed, case-insensitive."""
    return (value or "").strip().lower()


# ---------------------------------------------------------
# Schedule
# ---------------------------------------------------------


def get_settings_row(db: Session) -> AirtableSyncSettingsV2:
    """The single settings row, created with its defaults if the migration
    has not inserted it (fresh test databases)."""
    row = db.get(AirtableSyncSettingsV2, SETTINGS_ROW_ID)
    if row is None:
        row = AirtableSyncSettingsV2(id=SETTINGS_ROW_ID)
        db.add(row)
        db.flush()
    return row


def serialize_settings(row: AirtableSyncSettingsV2, now: datetime | None = None) -> dict:
    """`next_slot`: the schedule's next slot after `now`, any frequency; null
    when it is off or invalid (the tab's "Next run")."""
    # Local: the scheduler imports this module.
    from app.services.airtable_sync.scheduler import upcoming_slot

    return {
        "schedule_enabled": bool(row.schedule_enabled),
        "frequency": row.frequency,
        "run_time": row.run_time.strftime("%H:%M"),
        "run_weekday": row.run_weekday,
        "interval_minutes": row.interval_minutes,
        "timezone": row.timezone,
        "next_slot": upcoming_slot(row, now or _utc_now()),
        "last_scheduled_slot": row.last_scheduled_slot,
        "updated_by_email": row.updated_by_email,
        "updated_at": row.updated_at,
        # The mode and the review settings (2-way plan §5.1, §5.15), with
        # their own who/when: PUT /settings never touches them.
        "sync_mode": row.sync_mode or DEFAULT_SYNC_MODE,
        "review_scopes": bool(row.review_scopes),
        "review_assignments": bool(row.review_assignments),
        "sync_mode_updated_by_email": row.sync_mode_updated_by_email,
        "sync_mode_updated_at": row.sync_mode_updated_at,
        # When 2-way was last switched on; null in 1-way (§5.17).
        "two_way_since": row.two_way_since,
    }


def update_settings(
    db: Session,
    *,
    schedule_enabled: bool,
    frequency: str,
    run_time: time,
    run_weekday: int | None,
    timezone_name: str,
    actor_email: str,
    interval_minutes: int | None = None,
) -> dict:
    """Replace the schedule. A weekly schedule needs a weekday; a daily one
    must not carry one (it would be silently ignored, and then come back
    the day someone switches to weekly). Likewise an interval schedule needs
    `interval_minutes` and has no weekday, and only it may carry minutes
    (plan §5.1). `run_time` is stored for every frequency (the UI sends the
    stored one back); an interval schedule ignores it."""
    if frequency not in FREQUENCIES:
        raise AirtableSyncError("invalid_frequency", f"Frequency must be one of {', '.join(FREQUENCIES)}.")
    if frequency == "weekly" and run_weekday is None:
        raise AirtableSyncError("weekday_required", "A weekly schedule needs a weekday.")
    if frequency == "daily" and run_weekday is not None:
        raise AirtableSyncError("weekday_not_allowed", "A daily schedule has no weekday.")
    if frequency == "interval":
        if run_weekday is not None:
            raise AirtableSyncError("weekday_not_allowed", "An interval schedule has no weekday.")
        if interval_minutes is None:
            raise AirtableSyncError("interval_required", "An interval schedule needs an interval.")
        if interval_minutes not in INTERVAL_MINUTES:
            raise AirtableSyncError(
                "invalid_interval",
                f"The interval must be one of {', '.join(map(str, INTERVAL_MINUTES))} minutes.",
                interval_minutes=interval_minutes,
            )
    elif interval_minutes is not None:
        raise AirtableSyncError("interval_not_allowed", f"A {frequency} schedule has no interval.")
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise AirtableSyncError(
            "invalid_timezone", f"{timezone_name!r} is not a known time zone.", timezone=timezone_name
        ) from exc

    row = get_settings_row(db)
    row.schedule_enabled = schedule_enabled
    row.frequency = frequency
    row.run_time = run_time.replace(second=0, microsecond=0)
    row.run_weekday = run_weekday
    row.interval_minutes = interval_minutes
    row.timezone = timezone_name
    row.updated_by_email = actor_email
    row.updated_at = _utc_now()
    db.flush()
    return serialize_settings(row)


# ---------------------------------------------------------
# The sync mode (AI Docs/plan_airtable_two_way_sync_2026-11-14.md §5.1, §5.15)
# ---------------------------------------------------------

# The bulk-job choice during which the mode may not change (2-way plan §5.1).
# No job can carry it before phase 2W-10; the check is written against the
# job's `choice` column so it holds from then on.
ACCEPT_HUB_CHOICE = "accept_hub"


@dataclass(frozen=True)
class RunMode:
    """What a run reads once, at its start (`RunContext`). The review
    settings are off in 1-way whatever is stored (§5.15 "2-way only")."""

    sync_mode: str = DEFAULT_SYNC_MODE
    review_scopes: bool = False
    review_assignments: bool = False
    # The line between the backlog and what a run sends by itself (§5.17);
    # None: nothing is automatic.
    two_way_since: datetime | None = None


def run_mode(row: AirtableSyncSettingsV2) -> RunMode:
    mode = row.sync_mode or DEFAULT_SYNC_MODE
    if mode != "two_way":
        return RunMode(sync_mode=mode)
    return RunMode(mode, bool(row.review_scopes), bool(row.review_assignments), row.two_way_since)


def _refuse_mode_change_during_accept_hub(db: Session) -> None:
    """409 `bulk_in_progress` while a live (not stale) "Accept all from Hub"
    job exists. Takes the sync lock first, as a job start does, so a start
    and a mode change cannot cross."""
    # Local: both import this module.
    from app.services.airtable_sync import bulk_jobs
    from app.services.airtable_sync.runner import as_utc, take_sync_lock

    take_sync_lock(db)
    job = bulk_jobs.running_job(db)
    if job is None or job.choice != ACCEPT_HUB_CHOICE or bulk_jobs.is_stale(job):
        return
    started_at = as_utc(job.started_at)
    raise AirtableSyncError(
        "bulk_in_progress",
        f"The sync mode cannot change while \"Accept all from Hub\" is in progress (started by "
        f"{job.started_by_email or 'an admin'} at {started_at.isoformat(timespec='seconds')}). "
        "Try again when it ends.",
        job_id=job.id,
        started_by_email=job.started_by_email,
        started_at=started_at.isoformat(),
    )


def update_mode(
    db: Session,
    *,
    mode: str,
    review_scopes: bool,
    review_assignments: bool,
    actor_email: str,
) -> dict:
    """Replace the mode and both review settings (a strict full replace,
    like the schedule) and stamp who and when. Changing the MODE is refused
    while "Accept all from Hub" runs; changing only the review settings is
    not. Returns the settings payload."""
    if mode not in SYNC_MODES:
        raise AirtableSyncError("invalid_mode", f"The sync mode must be one of {', '.join(SYNC_MODES)}.", mode=mode)
    row = get_settings_row(db)
    current = row.sync_mode or DEFAULT_SYNC_MODE
    if mode != current:
        _refuse_mode_change_during_accept_hub(db)
    now = _utc_now()
    # `two_way_since` moves only when the MODE does: set on 1-way → 2-way,
    # cleared on the way back, untouched by a review-only change (§5.17: it
    # is the line between the backlog and new additions).
    if mode == "two_way" and current != "two_way":
        row.two_way_since = now
    elif mode != "two_way":
        row.two_way_since = None
    row.sync_mode = mode
    row.review_scopes = bool(review_scopes)
    row.review_assignments = bool(review_assignments)
    row.sync_mode_updated_by_email = actor_email
    row.sync_mode_updated_at = now
    db.flush()
    return serialize_settings(row)


# ---------------------------------------------------------
# Run notifications (each admin's own)
# ---------------------------------------------------------


def get_notifications_mode(db: Session, user_id: int) -> str:
    """The caller's mode; NULL (never chose) reads as the default, unstored."""
    mode = db.get(UserV2, user_id).airtable_sync_notifications_mode
    return AIRTABLE_SYNC_NOTIFICATION_DEFAULT_MODE if mode is None else mode


def set_notifications_mode(db: Session, user_id: int, mode: str) -> str:
    db.get(UserV2, user_id).airtable_sync_notifications_mode = mode
    db.flush()
    return mode


# ---------------------------------------------------------
# Designation → role mapping
# ---------------------------------------------------------


@dataclass(frozen=True)
class MappingEntry:
    designation: str
    action: str
    role_id: int | None
    # The Airtable option's id, when the screen knows it (B-2 sends it;
    # owner, 2026-12-12, decision 14). Not checked against Airtable here: an
    # id no option has makes the row stale at the next run.
    choice_id: str | None = None


def list_mappings(db: Session) -> list[dict]:
    """Every mapping row, ordered by Designation. `status` is 'unmapped'
    when the row maps to a role that has since been deleted (`role_id` went
    NULL): the sync treats that Designation as unmapped and warns."""
    roles = {r.id: r.name for r in db.query(RoleV2.id, RoleV2.name).all()}
    rows = db.query(AirtableDesignationMappingV2).all()
    rows.sort(key=lambda r: normalize_designation(r.designation))
    return [
        {
            "id": r.id,
            "designation": r.designation,
            "action": r.action,
            "role_id": r.role_id,
            "role_name": roles.get(r.role_id) if r.role_id is not None else None,
            "status": "unmapped" if r.action == "role" and r.role_id is None else "ok",
            "choice_id": r.choice_id,
            "last_seen_name": r.last_seen_name,
            "updated_by_email": r.updated_by_email,
            "updated_at": r.updated_at,
        }
        for r in rows
    ]


def _validate_entries(db: Session, entries: Sequence[MappingEntry]) -> None:
    seen: dict[str, str] = {}
    seen_choices: set[str] = set()
    # role id -> the first Designation naming it (MW28: one to one).
    roles_used: dict[int, str] = {}
    for entry in entries:
        key = normalize_designation(entry.designation)
        if not key:
            raise AirtableSyncError("empty_designation", "A Designation cannot be empty.")
        if key in seen:
            raise AirtableSyncError(
                "duplicate_designation",
                f"{entry.designation.strip()!r} is listed twice.",
                designation=entry.designation.strip(),
            )
        seen[key] = entry.designation
        if entry.choice_id is not None:
            if entry.choice_id in seen_choices:
                raise AirtableSyncError(
                    "duplicate_choice_id",
                    "Two rows name the same Airtable option.",
                    choice_id=entry.choice_id,
                )
            seen_choices.add(entry.choice_id)
        if entry.action not in DESIGNATION_ACTIONS:
            raise AirtableSyncError("invalid_action", f"Action must be one of {', '.join(DESIGNATION_ACTIONS)}.")
        if entry.action == "dont_sync":
            if entry.role_id is not None:
                raise AirtableSyncError(
                    "role_not_allowed",
                    f"{entry.designation.strip()!r} is set to \"Don't sync\", so it cannot also name a role.",
                    designation=entry.designation.strip(),
                )
            continue
        if entry.role_id is None:
            raise AirtableSyncError(
                "role_required",
                f"Pick a role for {entry.designation.strip()!r}, or choose \"Don't sync\".",
                designation=entry.designation.strip(),
            )
        role = db.get(RoleV2, entry.role_id)
        if role is None:
            raise AirtableSyncError("role_not_found", "That role does not exist.", role_id=entry.role_id)
        # Admin is never handed out by the sync: an Airtable edit must not be
        # able to make someone a Hub Admin (v1 plan D1).
        if role.key == HUB_ADMIN_ROLE_KEY:
            raise AirtableSyncError(
                "admin_role_not_allowed",
                "The Admin role cannot be given by the Airtable sync.",
                role_id=role.id,
            )
        # The public role ("User") may only sit on the Hub scope, and a
        # Program Roles row always names a program (plan v2 A2).
        if role.is_public:
            raise AirtableSyncError(
                "public_role_not_allowed",
                f"{role.name!r} can only be held on the Hub scope, and Program Roles always name a program.",
                role_id=role.id,
            )
        # Any other system role (MW33): its name and place are the Hub's own.
        if role.is_system:
            raise AirtableSyncError(
                "system_role_not_allowed",
                f"'{role.name}' is a system role and cannot be given by the Airtable sync.",
                role_id=role.id,
            )
        # One to one (MW28): a role follows one Designation's name.
        other = roles_used.get(role.id)
        if other is not None:
            raise AirtableSyncError(
                "role_already_mapped",
                f"'{role.name}' already follows the Designation '{other}'. A role can follow only one Designation.",
                role_id=role.id,
                designation=entry.designation.strip(),
                other_designation=other,
            )
        roles_used[role.id] = entry.designation.strip()


def replace_mappings(db: Session, entries: Sequence[MappingEntry], *, actor_email: str) -> list[dict]:
    """Full replace, validated as a whole before anything is written.
    A row is matched by its option id first, then by its Designation
    (decision 14). Matched rows are UPDATED in place (keeping their id and
    only bumping `updated_*` when something changed), new ones are inserted,
    and rows left out are deleted. A save never clears an option id the
    runs filled: an entry without one keeps the row's.

    Written in three flushes so the unique indexes (Designation, option id,
    and one role per mapping, MW28) never see a half-applied state, e.g.
    two rows swapping their roles: rows left out are deleted, then every
    changing role / option id is cleared, then the new values are set."""
    _validate_entries(db, entries)

    rows = db.query(AirtableDesignationMappingV2).all()
    by_choice = {r.choice_id: r for r in rows if r.choice_id}
    by_name = {normalize_designation(r.designation): r for r in rows}
    now = _utc_now()
    matched: list[tuple[MappingEntry, AirtableDesignationMappingV2 | None]] = []
    used: set[int] = set()
    for entry in entries:
        row = by_choice.get(entry.choice_id) if entry.choice_id else None
        if row is None or row.id in used:
            row = by_name.get(normalize_designation(entry.designation))
        if row is not None and row.id in used:
            row = None
        if row is not None:
            used.add(row.id)
        matched.append((entry, row))

    for row in rows:
        if row.id not in used:
            db.delete(row)
    db.flush()

    def target(entry: MappingEntry, row: AirtableDesignationMappingV2 | None) -> tuple:
        choice_id = entry.choice_id if entry.choice_id is not None else (row.choice_id if row else None)
        return entry.designation.strip(), entry.action, entry.role_id, choice_id

    changing = [
        (entry, row) for entry, row in matched
        if row is not None and (row.designation, row.action, row.role_id, row.choice_id) != target(entry, row)
    ]
    for entry, row in changing:
        _, _, role_id, choice_id = target(entry, row)
        if row.role_id != role_id:
            row.role_id = None
        if row.choice_id != choice_id:
            row.choice_id = None
    db.flush()

    for entry, row in changing:
        row.designation, row.action, row.role_id, row.choice_id = target(entry, row)
        row.updated_by_email = actor_email
        row.updated_at = now
    db.flush()
    for entry, row in matched:
        if row is None:
            db.add(
                AirtableDesignationMappingV2(
                    designation=entry.designation.strip(),
                    action=entry.action,
                    role_id=entry.role_id,
                    choice_id=entry.choice_id,
                    updated_by_email=actor_email,
                    updated_at=now,
                )
            )
    db.flush()
    return list_mappings(db)
