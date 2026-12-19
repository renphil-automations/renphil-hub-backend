"""Airtable → Hub sync router (AI Docs/plan_airtable_sync_v2_2026-10-21.md §9;
v1 plan §7).

Hub Admins only, for every endpoint.

  GET  /v2/airtable-sync/settings   the schedule
  PUT  /v2/airtable-sync/settings
  PUT  /v2/airtable-sync/mode       the sync mode + the two review settings
                                     (GET /settings returns them)
  GET  /v2/airtable-sync/notification-preference   the caller's own "Receive
  PUT  /v2/airtable-sync/notification-preference   run notifications" choice
  GET  /v2/airtable-sync/mappings   Designation → role, plus the live
                                     Designation choices from Airtable
  PUT  /v2/airtable-sync/mappings   full replace
  POST /v2/airtable-sync/runs       start a run (202) or 409 if one is going
  GET  /v2/airtable-sync/runs       history, newest first
  GET  /v2/airtable-sync/runs/{id}  one run (the tab polls it)
  GET  /v2/airtable-sync/runs/{id}/log   a run's log, paginated
  GET  /v2/airtable-sync/status     schedule, current/last run, open items
  GET  /v2/airtable-sync/items      conflicts / warnings, paginated
  GET  /v2/airtable-sync/answers    what admins answered, newest first
  POST /v2/airtable-sync/items/{id}/resolve   answer one (409 during a run)
  POST /v2/airtable-sync/items/bulk-resolve   one choice for several items,
                                     in this request
  POST /v2/airtable-sync/bulk-jobs  the same in the background (202); the
                                     tab follows it through /status
  GET  /v2/airtable-sync/bulk-jobs/{id}        one job's progress
  POST /v2/airtable-sync/bulk-jobs/{id}/stop   stop before its next item

The scheduler tick (`POST /v2/airtable-sync/tick`) is token-only, so it lives
in routers/airtable_sync_tick.py, outside this router's Hub Admin gate.
"""

from __future__ import annotations

import logging
from datetime import time

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db_v2.database import get_db_v2
from app.dependencies import CurrentHubUser, get_current_hub_user, get_current_user, require_hub_admin
from app.schemas.airtable_sync import (
    BulkJobAPIResponse,
    BulkResolveAPIResponse,
    BulkResolveRequest,
    StartBulkJobRequest,
    SyncAnswersAPIResponse,
    DesignationMappingsAPIResponse,
    ItemStatusFilter,
    LogEntity,
    NotificationPreferenceAPIResponse,
    ReplaceDesignationMappingsRequest,
    ResolveItemAPIResponse,
    ResolveItemRequest,
    SyncItemsAPIResponse,
    StartRunAPIResponse,
    StartRunRequest,
    SyncLogAPIResponse,
    SyncRunAPIResponse,
    SyncRunListAPIResponse,
    SyncSettingsAPIResponse,
    SyncStatusAPIResponse,
    UpdateNotificationPreferenceRequest,
    UpdateSyncModeRequest,
    UpdateSyncSettingsRequest,
)
from app.config import get_settings
from app.services.airtable_sync import (
    airtable_reader,
    bulk_jobs,
    designations,
    middleware_source,
    resolutions,
    runs_service,
    settings_service,
)
from app.services.airtable_sync.bulk_jobs import BulkJobRunner, get_bulk_job_runner
from app.services.airtable_sync.runner import (
    SyncRunner,
    get_sync_runner,
    is_stale,
    renames_started,
    running_run,
    take_sync_lock,
)
from app.services.airtable_sync.settings_service import AirtableSyncError, MappingEntry

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v2/airtable-sync",
    tags=["Airtable Sync"],
    dependencies=[Depends(get_current_user), Depends(require_hub_admin)],
)

FORBIDDEN_RESPONSE = {403: {"description": "Hub Admin access required"}}
CONFLICT_RESPONSE = {409: {"description": "A sync rule was violated"}}


def _conflict(error: AirtableSyncError) -> HTTPException:
    """Same 409 shape as the RBAC routers: `{"code", "message", ...}`."""
    return HTTPException(
        status_code=409,
        detail={"code": error.code, "message": error.message, **error.details},
    )


# ---------------------------------------------------------
# Schedule
# ---------------------------------------------------------


@router.get(
    "/settings",
    response_model=SyncSettingsAPIResponse,
    summary="Get the sync schedule",
    responses=FORBIDDEN_RESPONSE,
)
def get_sync_settings(db: Session = Depends(get_db_v2)):
    row = settings_service.get_settings_row(db)
    db.commit()  # persists the row if this read created it
    return {"data": settings_service.serialize_settings(row)}


@router.put(
    "/settings",
    response_model=SyncSettingsAPIResponse,
    summary="Replace the sync schedule",
    responses={**FORBIDDEN_RESPONSE, **CONFLICT_RESPONSE},
)
def update_sync_settings(
    request: UpdateSyncSettingsRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    hours, minutes = (int(part) for part in request.run_time.split(":"))
    try:
        data = settings_service.update_settings(
            db,
            schedule_enabled=request.schedule_enabled,
            frequency=request.frequency,
            run_time=time(hours, minutes),
            run_weekday=request.run_weekday,
            interval_minutes=request.interval_minutes,
            timezone_name=request.timezone.strip(),
            actor_email=current.email,
        )
    except AirtableSyncError as e:
        raise _conflict(e)
    db.commit()
    return {"data": data}


@router.put(
    "/mode",
    response_model=SyncSettingsAPIResponse,
    summary="Set the sync mode and the two review settings",
    responses={
        **FORBIDDEN_RESPONSE,
        409: {
            "description": (
                "The mode can't change while \"Accept all from Hub\" is in progress, "
                "or 2-way was asked for while the sync does not read through the middleware"
            )
        },
    },
)
def update_sync_mode(
    request: UpdateSyncModeRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    runner: SyncRunner = Depends(get_sync_runner),
):
    """A full replace of `{mode, review_scopes, review_assignments}`
    (2-way plan §5.1, §5.15). Returns the same payload as GET /settings.
    Switching TO 2-way needs the middleware source; switching to 1-way is
    always allowed."""
    if request.mode == "two_way":
        problem = airtable_reader.two_way_source_problem(runner.settings_provider())
        if problem is not None:
            raise _conflict(AirtableSyncError(airtable_reader.TWO_WAY_SOURCE_CODE, problem))
    try:
        data = settings_service.update_mode(
            db,
            mode=request.mode,
            review_scopes=request.review_scopes,
            review_assignments=request.review_assignments,
            actor_email=current.email,
        )
    except AirtableSyncError as e:
        db.rollback()
        raise _conflict(e)
    db.commit()
    return {"data": data}


# ---------------------------------------------------------
# Run notifications (each admin's own)
# ---------------------------------------------------------


@router.get(
    "/notification-preference",
    response_model=NotificationPreferenceAPIResponse,
    summary="Get which run notifications the caller receives",
    responses=FORBIDDEN_RESPONSE,
)
def get_notification_preference(
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    return {"data": {"mode": settings_service.get_notifications_mode(db, current.hub_user_id)}}


@router.put(
    "/notification-preference",
    response_model=NotificationPreferenceAPIResponse,
    summary="Set which run notifications the caller receives",
    responses=FORBIDDEN_RESPONSE,
)
def update_notification_preference(
    request: UpdateNotificationPreferenceRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    mode = settings_service.set_notifications_mode(db, current.hub_user_id, request.mode)
    db.commit()
    return {"data": {"mode": mode}}


# ---------------------------------------------------------
# Designation → role mapping
# ---------------------------------------------------------


def _mappings_payload(db: Session) -> dict:
    """The mapping rows plus the live Designation choices. An Airtable
    failure never fails the request: the mapping is still shown (and
    editable), with `choices_error` saying why the choices are missing.

    Middleware mode with the options gate on (plan §4.2, last paragraph):
    the options are read live through the adapter, 10 s and no retries,
    with their ids; mappings are matched to them by id (or by name for a
    mapping the next run will link) and marked `stale` when none fits.

    Middleware mode with the gate off (plan §3.5, A-c, owner 2026-12-11):
    the mapped Designations plus the ones the last succeeded run read, with
    `choices_complete: false` (an option nobody holds yet is missing)."""
    mappings = settings_service.list_mappings(db)
    choices: list[str] = []
    options: list[middleware_source.DesignationOption] | None = None
    choices_error: str | None = None
    choices_complete = True
    try:
        if airtable_reader.configured_source() == airtable_reader.SOURCE_MIDDLEWARE:
            if designations.gate_open():
                config = airtable_reader.build_config(get_settings())
                try:
                    options = middleware_source.read_designation_options(config, quick=True)
                except airtable_reader.AirtableReadError as exc:
                    logger.warning("Could not read the Designation options from the middleware: %s", exc)
                    choices_error = "Could not read the Designation options from the middleware."
                else:
                    choices = [o.name for o in options]
            else:
                choices = runs_service.designations_in_use(db, [m["designation"] for m in mappings])
                choices_complete = False
        else:
            choices = airtable_reader.designation_choices()
    except airtable_reader.AirtableSyncConfigError as exc:
        choices_error = f"Airtable is not configured for the sync: {str(exc).rstrip('.')}."
    except LookupError as exc:
        choices_error = str(exc)
    except Exception:  # network / HTTP / auth — details go to the log only
        logger.exception("Could not read the Program Roles Designation choices from Airtable")
        choices_error = "Could not read the Designation choices from Airtable."
    if options is not None:
        stale, unmapped = designations.screen_state(mappings, options)
        for m in mappings:
            m["stale"] = stale[m["id"]]
    else:
        mapped = {settings_service.normalize_designation(m["designation"]) for m in mappings}
        unmapped = [c for c in choices if settings_service.normalize_designation(c) not in mapped]
    return {
        "mappings": mappings,
        "designation_choices": choices,
        "designation_options": designations.as_payload(options or []),
        "unmapped_choices": unmapped,
        "choices_error": choices_error,
        "choices_complete": choices_complete,
    }


def _pending_renames(db: Session) -> list[dict]:
    """Which run will rename each mapped role whose name differs from its
    Designation (plan §4.2, "Saving a mapping while a run is going"). Called
    under the sync lock, after the save's writes: a running real run that
    has not recorded `renames_started` will read them in its renames step
    (it takes the same lock first); otherwise the next real run renames.
    Empty while the options gate is off (no run renames then)."""
    if not designations.gate_open():
        return []
    current = running_run(db)
    this_run = current is not None and not is_stale(current) and current.trigger != "preview" and not renames_started(current)
    return [
        {**r, "by": "this_run" if this_run else "next_run", "run_id": current.id if this_run else None}
        for r in designations.pending_renames(db)
    ]


@router.get(
    "/mappings",
    response_model=DesignationMappingsAPIResponse,
    summary="Get the Designation → role mapping",
    responses=FORBIDDEN_RESPONSE,
)
def get_designation_mappings(db: Session = Depends(get_db_v2)):
    return {"data": _mappings_payload(db)}


@router.put(
    "/mappings",
    response_model=DesignationMappingsAPIResponse,
    summary="Replace the Designation → role mapping",
    responses={**FORBIDDEN_RESPONSE, **CONFLICT_RESPONSE},
)
def replace_designation_mappings(
    request: ReplaceDesignationMappingsRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    """Not blocked by a running run (MW29). The save takes the sync lock
    (never `refuse_if_running`; owner, 2026-12-12), writes, then answers
    which run will rename each mapped role (`renames`)."""
    entries = [MappingEntry(m.designation, m.action, m.role_id, m.choice_id) for m in request.mappings]
    take_sync_lock(db)
    try:
        settings_service.replace_mappings(db, entries, actor_email=current.email)
    except AirtableSyncError as e:
        raise _conflict(e)
    renames = _pending_renames(db)
    db.commit()
    return {"data": {**_mappings_payload(db), "renames": renames}}


# ---------------------------------------------------------
# Runs
# ---------------------------------------------------------

NOT_FOUND_RESPONSE = {404: {"description": "No such run"}}


@router.post(
    "/runs",
    status_code=202,
    response_model=StartRunAPIResponse,
    summary="Start a run (or a preview)",
    responses={
        **FORBIDDEN_RESPONSE,
        409: {"description": "A run is already in progress, or the drop to accept is not the latest run's"},
    },
)
def start_run(
    request: StartRunRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    runner: SyncRunner = Depends(get_sync_runner),
):
    """Takes the one-run lock and returns at once; the run continues in the
    background. Poll `GET /runs/{id}` for its status."""
    try:
        started = runner.start(
            db,
            steps=request.steps,
            preview=request.preview,
            started_by_user_id=current.hub_user_id,
            started_by_email=current.email,
            accept_row_drop_run_id=request.accept_row_drop_run_id,
        )
    except AirtableSyncError as e:
        raise _conflict(e)
    # Commit BEFORE launching: the run's thread reads with its own session.
    db.commit()
    runner.launch(started)
    return {"data": {"run_id": started.run_id}}


@router.get(
    "/runs",
    response_model=SyncRunListAPIResponse,
    summary="Run history, newest first",
    responses=FORBIDDEN_RESPONSE,
)
def list_runs(limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db_v2)):
    return {"data": runs_service.list_runs(db, limit)}


@router.get(
    "/runs/{run_id}",
    response_model=SyncRunAPIResponse,
    summary="One run",
    responses={**FORBIDDEN_RESPONSE, **NOT_FOUND_RESPONSE},
)
def get_run(run_id: int, db: Session = Depends(get_db_v2)):
    run = runs_service.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return {"data": runs_service.serialize_one_run(db, run)}


@router.get(
    "/runs/{run_id}/log",
    response_model=SyncLogAPIResponse,
    summary="A run's log, oldest first, paginated",
    responses={**FORBIDDEN_RESPONSE, **NOT_FOUND_RESPONSE},
)
def get_run_log(
    run_id: int,
    entity: LogEntity | None = None,
    action: str | None = Query(None, max_length=48),
    q: str | None = Query(None, max_length=200),
    cursor: int | None = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db_v2),
):
    if runs_service.get_run(db, run_id) is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return {
        "data": runs_service.list_log(db, run_id, entity=entity, action=action, q=q, cursor=cursor, limit=limit)
    }


@router.get(
    "/status",
    response_model=SyncStatusAPIResponse,
    summary="The tab's status: schedule, current and last run, open items",
    responses=FORBIDDEN_RESPONSE,
)
def get_sync_status(db: Session = Depends(get_db_v2), runner: SyncRunner = Depends(get_sync_runner)):
    data = runs_service.status_payload(db, runner.settings_provider())
    db.commit()  # persists the settings row if this read created it
    return {"data": data}


# ---------------------------------------------------------
# Items: conflicts and warnings (plan v2 §6; v1 plan §5.4)
# ---------------------------------------------------------

ITEM_NOT_FOUND_RESPONSE = {404: {"description": "No such item"}}


@router.get(
    "/items",
    response_model=SyncItemsAPIResponse,
    summary="Conflicts and warnings, oldest first, paginated",
    responses=FORBIDDEN_RESPONSE,
)
def list_items(
    status: ItemStatusFilter = "open",
    kind: str | None = Query(None, max_length=48),
    entity: LogEntity | None = None,
    q: str | None = Query(None, max_length=200),
    cursor: int | None = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db_v2),
):
    return {
        "data": resolutions.list_items(
            db,
            status=None if status == "all" else status,
            kind=kind,
            entity=entity,
            q=q,
            cursor=cursor,
            limit=limit,
        )
    }


@router.get(
    "/answers",
    response_model=SyncAnswersAPIResponse,
    summary="The answers admins gave, newest first, paginated",
    responses=FORBIDDEN_RESPONSE,
)
def list_answers(
    user: str | None = Query(None, max_length=320),
    choice: str | None = Query(None, max_length=48),
    sent_only: bool = False,
    q: str | None = Query(None, max_length=200),
    cursor: int | None = Query(None, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db_v2),
):
    """`user`: the admin who answered. `sent_only`: only what changed, or
    may have changed, Airtable."""
    return {
        "data": runs_service.list_answers(
            db, user=user, choice=choice, sent_only=sent_only, q=q, cursor=cursor, limit=limit
        )
    }


@router.post(
    "/items/{item_id}/resolve",
    response_model=ResolveItemAPIResponse,
    summary="Answer one conflict or warning",
    responses={
        **FORBIDDEN_RESPONSE,
        **ITEM_NOT_FOUND_RESPONSE,
        409: {"description": "A run is in progress, or the choice can't be applied"},
    },
)
def resolve_item(
    item_id: int,
    request: ResolveItemRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    """Applies the choice at once (from the Airtable values of the latest
    run) and logs it. Refused with 409 while a run is going."""
    post = resolutions.PostCommit()
    try:
        data = resolutions.resolve_item(db, item_id, choice=request.choice, data=request.data, current=current, post_commit=post)
    except AirtableSyncError as e:
        db.rollback()
        resolutions.keep_after_rollback(db, e)  # a fact about Airtable, kept though the answer isn't
        raise _conflict(e)
    if data is None:
        db.rollback()
        raise HTTPException(status_code=404, detail="Item not found")
    db.commit()
    post.run(db)  # old headshot objects, then the lock sweep: after the commit
    return {"data": data}


@router.post(
    "/items/bulk-resolve",
    response_model=BulkResolveAPIResponse,
    summary="Answer several items with one choice (Accept all / Keep all)",
    responses={**FORBIDDEN_RESPONSE, 409: {"description": "A run is in progress"}},
)
def bulk_resolve_items(
    request: BulkResolveRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    """One transaction per item, in id order, stopping at the first error:
    `failed` names it (with the 409 it would have answered) and
    `not_attempted` lists the rest. 409 if a run is in progress at the start;
    one starting midway stops the loop like any other error."""
    try:
        data = resolutions.bulk_resolve(
            db, item_ids=request.item_ids, run_id=request.run_id, kind=request.kind, choice=request.choice, current=current
        )
    except AirtableSyncError as e:
        db.rollback()
        raise _conflict(e)
    return {"data": data}


# ---------------------------------------------------------
# Background bulk answers (owner, 2026-10-27)
# ---------------------------------------------------------

JOB_NOT_FOUND_RESPONSE = {404: {"description": "No such bulk job"}}


@router.post(
    "/bulk-jobs",
    status_code=202,
    response_model=BulkJobAPIResponse,
    summary="Answer several items with one choice, in the background",
    responses={**FORBIDDEN_RESPONSE, 409: {"description": "A run or another bulk answer is in progress"}},
)
def start_bulk_job(
    request: StartBulkJobRequest,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
    job_runner: BulkJobRunner = Depends(get_bulk_job_runner),
):
    """Fixes the items (as bulk-resolve picks them) and returns at once; the
    job answers them one by one in the background, stopping at the first
    error. Every other answer is refused (409 `bulk_in_progress`) until it
    ends. Follow it through `GET /status` or `GET /bulk-jobs/{id}`."""
    try:
        started = bulk_jobs.start_job(
            db,
            item_ids=request.item_ids,
            run_id=request.run_id,
            kind=request.kind,
            choice=request.choice,
            label=request.label,
            current=current,
        )
    except AirtableSyncError as e:
        db.rollback()
        raise _conflict(e)
    # Commit BEFORE launching: the job's thread reads with its own session.
    db.commit()
    job_runner.launch(started)
    db.expire_all()
    return {"data": bulk_jobs.serialize_job(bulk_jobs.get_job(db, started.job_id))}


@router.get(
    "/bulk-jobs/{job_id}",
    response_model=BulkJobAPIResponse,
    summary="One bulk job's progress",
    responses={**FORBIDDEN_RESPONSE, **JOB_NOT_FOUND_RESPONSE},
)
def get_bulk_job(job_id: int, db: Session = Depends(get_db_v2)):
    job = bulk_jobs.get_job(db, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Bulk job not found")
    return {"data": bulk_jobs.serialize_job(job)}


@router.post(
    "/bulk-jobs/{job_id}/stop",
    response_model=BulkJobAPIResponse,
    summary="Stop a bulk job before its next item",
    responses={**FORBIDDEN_RESPONSE, **JOB_NOT_FOUND_RESPONSE, 409: {"description": "The job has already ended"}},
)
def stop_bulk_job(
    job_id: int,
    db: Session = Depends(get_db_v2),
    current: CurrentHubUser = Depends(get_current_hub_user),
):
    """Items already answered stay answered; the rest stay open."""
    try:
        job = bulk_jobs.request_stop(db, job_id, actor_email=current.email)
    except AirtableSyncError as e:
        db.rollback()
        raise _conflict(e)
    if job is None:
        db.rollback()
        raise HTTPException(status_code=404, detail="Bulk job not found")
    db.commit()
    return {"data": bulk_jobs.serialize_job(job)}
