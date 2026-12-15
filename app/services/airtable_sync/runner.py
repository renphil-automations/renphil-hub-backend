"""The sync's run machinery (v1 plan §5.1; plan v2 R1–R3, §8).

  start   take the lock (insert the `running` run row) — in the caller's
          transaction; the caller commits, then calls `launch`
  launch  hand the run to the executor: a background thread in production
  execute read all four Airtable tables (fail fast on a missing field), run
          the ticked steps in the fixed order, record summary/status; the
          row's summary is also published as each step starts
          (`current_step`, `_progress`), for the tab's progress line

A real run notifies the Hub Admins whose mode takes that note when it starts
(in `launch`, so only after the caller's commit: a 409 notifies nobody) and
when its row is closed (`_finish`); previews notify nobody (notifications.py,
v1 C3).

The lock is the `running` row itself (owner's choice, 2026-10-22; see
AirtableSyncRunV2): at most one row may be `running`, enforced by the partial
unique index `uq_airtable_sync_runs_running`. Every kind of run takes it —
manual, scheduled and preview (v1 C1). Item resolutions can't insert a run
row, so they and `start` share a transaction-scoped advisory lock
(`take_sync_lock`): a resolve refuses while a live run exists, and a start
waits for a resolve in progress (`refuse_if_running`).
A `running` row whose heartbeat is STALE_AFTER old is marked `interrupted` by
the next start or scheduler tick (`reap_stale`), so a restart that killed the
thread never wedges the sync.

Everything a run needs from outside (session factory, executor, Airtable
source, settings, step functions, heartbeat interval) is injectable, so the
tests run a whole run synchronously against SQLite and a fake Airtable.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import event, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db_v2.models.airtable_sync import (
    DEFAULT_SYNC_MODE,
    ENTITIES,
    RUN_STEPS,
    AirtableSyncLogV2,
    AirtableSyncRunV2,
    AirtableSyncSettingsV2,
)
from app.services.airtable_sync import airtable_reader, airtable_writer, designations, middleware_sink
from app.services.airtable_sync.additions import Additions
from app.services.airtable_sync.airtable_reader import (
    AirtableReadError,
    AirtableSource,
    AirtableSyncConfigError,
    RowDropError,
    Snapshot,
    SyncConfig,
)
from app.services.airtable_sync.default_check import TRIGGER_STEP, default_check
from app.services.airtable_sync.lock_sweep import ACCESS_REMOVED, release_unauthorized_locks
from app.services.airtable_sync.notifications import SyncNotifier
from app.services.airtable_sync.settings_service import SETTINGS_ROW_ID, AirtableSyncError, RunMode, run_mode
from app.services.airtable_sync.steps import STEP_FUNCTIONS
from app.services.airtable_sync.two_way import TWO_WAY

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 15.0  # seconds (v1 plan §5.1)
STALE_AFTER = timedelta(minutes=5)
# Transaction-scoped advisory lock serializing a run's START with item
# resolutions (v1 C1): "ATSYNC". Held only for the start's / the resolve's
# own transaction, so it works through the transaction-mode pooler.
SYNC_LOCK_KEY = 0x4154_5359_4E43

INTERRUPTED_ERROR = (
    "No heartbeat for 5 minutes: the run's process probably stopped (e.g. a restart). "
    "Marked interrupted when the next run started."
)
# The same, when the scheduler tick's reap closed the row (scheduler.tick).
INTERRUPTED_BY_TICK = (
    "No heartbeat for 5 minutes: the run's process probably stopped (e.g. a restart). "
    "Marked interrupted by the scheduler tick."
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands timezone-aware columns back naive; they were stored as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


class SyncRunInProgress(AirtableSyncError):
    """A start while another run holds the lock (409). Phase 9's scheduler
    tick catches this one to consume its slot."""


class PreviewWriteError(RuntimeError):
    """A preview step tried to write something other than its log."""


def order_steps(steps: Iterable[str]) -> tuple[str, ...]:
    """The ticked steps in the fixed run order, whatever order they were
    given in; repeats collapse. Empty or unknown → ValueError (the API
    rejects both with a 422 before getting here)."""
    wanted = set(steps)
    unknown = wanted - set(RUN_STEPS)
    if unknown:
        raise ValueError(f"Unknown step(s): {', '.join(sorted(unknown))}")
    if not wanted:
        raise ValueError("Tick at least one step.")
    return tuple(s for s in RUN_STEPS if s in wanted)


def liveness(run: AirtableSyncRunV2) -> datetime:
    """When the run last showed signs of life."""
    return as_utc(run.heartbeat_at) or as_utc(run.started_at)


def is_stale(run: AirtableSyncRunV2, now: datetime | None = None) -> bool:
    return run.status == "running" and (now or _utc_now()) - liveness(run) >= STALE_AFTER


def running_run(db: Session) -> AirtableSyncRunV2 | None:
    return db.query(AirtableSyncRunV2).filter(AirtableSyncRunV2.status == "running").first()


def last_succeeded_summary(db: Session, key: str, *, skip_accepted_previews: bool = False) -> Any:
    """`summary[key]` of the newest succeeded run (a preview or a scheduled
    run included: every run reads all four tables) that has it, or None.
    Used for the row-count guard (`row_count_reference`) and the mapping
    screen's stopgap (`designations`)."""
    rows = (
        db.query(AirtableSyncRunV2.summary, AirtableSyncRunV2.trigger)
        .filter(AirtableSyncRunV2.status == "succeeded")
        .order_by(AirtableSyncRunV2.started_at.desc(), AirtableSyncRunV2.id.desc())
        .limit(50)
        .all()
    )
    for summary, trigger in rows:
        if not isinstance(summary, dict) or summary.get(key) is None:
            continue
        if skip_accepted_previews and trigger == "preview" and summary.get("row_drop_accepted"):
            continue
        return summary[key]
    return None


def row_count_reference(db: Session) -> Any:
    """The `read` summary the row-count guard compares a run with: the
    newest succeeded run's, EXCEPT a preview that accepted a drop. Accepting
    a drop to look at a preview must not make the dropped counts the
    reference: the next import (the schedule's included) would then run on
    them with no guard and no acceptance. An import that accepted a drop
    does become the reference."""
    return last_succeeded_summary(db, "read", skip_accepted_previews=True)


def accepted_row_drop(db: Session, run_id: int) -> dict:
    """The `row_drop` of the failed run an admin answered with "Run again
    and accept the drop" (plan §3.9, A-b). The override is that run's drop
    and nothing wider: it must be a run the guard failed, and still the
    NEWEST run, so what is accepted is what the Run Log last showed."""
    run = db.get(AirtableSyncRunV2, run_id)
    drop = run.summary.get("row_drop") if run is not None and isinstance(run.summary, dict) else None
    if run is None or run.status != "failed" or not isinstance(drop, dict) or not drop:
        raise AirtableSyncError(
            "row_drop_not_found",
            f"Run {run_id} was not stopped by the row count check, so it has no drop to accept.",
            run_id=run_id,
        )
    newest = (
        db.query(AirtableSyncRunV2.id)
        .order_by(AirtableSyncRunV2.started_at.desc(), AirtableSyncRunV2.id.desc())
        .first()
    )
    if newest is None or newest[0] != run.id:
        raise AirtableSyncError(
            "row_drop_not_latest",
            f"Run {run_id} is no longer the latest run. Open the latest run and decide from what it read.",
            run_id=run_id,
            latest_run_id=newest[0] if newest else None,
        )
    return drop


def slot_utc(value: datetime) -> datetime:
    """A scheduled slot as stored and compared: aware UTC. SQLite keeps the
    wall time only, so every write and every equality query must use this
    one value."""
    return as_utc(value).astimezone(timezone.utc)


def attempts_for_slot(db: Session, slot: datetime) -> list[AirtableSyncRunV2]:
    """The scheduled attempts at `slot`, oldest first
    (plan_airtable_sync_retries_interval §3.1)."""
    return (
        db.query(AirtableSyncRunV2)
        .filter(AirtableSyncRunV2.scheduled_slot == slot_utc(slot))
        .order_by(AirtableSyncRunV2.id)
        .all()
    )


def real_success_after(db: Session, run_id: int) -> bool:
    """Whether a real run (manual or scheduled, any steps) newer than
    `run_id` has succeeded: it calls a slot's retries off. A preview writes
    nothing, so it doesn't count (owner, 2026-10-29, D4)."""
    return (
        db.query(AirtableSyncRunV2.id)
        .filter(
            AirtableSyncRunV2.id > run_id,
            AirtableSyncRunV2.trigger.in_(("manual", "scheduled")),
            AirtableSyncRunV2.status == "succeeded",
        )
        .first()
        is not None
    )


def reap_stale(db: Session, now: datetime, error: str) -> AirtableSyncRunV2 | None:
    """Mark a `running` row with a stale heartbeat `interrupted` (flush, no
    commit) and return it; None when there is none. The caller holds
    `take_sync_lock`. `start` calls it with INTERRUPTED_ERROR, the scheduler
    tick with INTERRUPTED_BY_TICK."""
    current = running_run(db)
    if current is None or not is_stale(current, now):
        return None
    logger.warning("Airtable sync run %s: no heartbeat since %s, marking it interrupted", current.id, liveness(current))
    current.status = "interrupted"
    current.finished_at = now
    current.error = error
    db.flush()  # free the index before an insert
    return current


def take_sync_lock(db: Session) -> None:
    """Serialize run starts and item resolutions for the rest of `db`'s
    transaction. A resolve takes it, then refuses if a live run exists; a
    start takes it before looking for one. So a start arriving mid-resolve
    waits for the resolve to commit, and a resolve arriving once a run's
    row is committed sees it and answers 409. No-op on SQLite (the tests
    are single-threaded)."""
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SYNC_LOCK_KEY})


def refuse_if_running(db: Session) -> None:
    """Take the lock, then 409 (`SyncRunInProgress`) if a live run holds the
    run lock. A stale `running` row (no heartbeat for 5 minutes) does not
    block: its thread is gone, as `start` also assumes."""
    take_sync_lock(db)
    current = running_run(db)
    if current is not None and not is_stale(current):
        raise _in_progress(current)


def _in_progress(run: AirtableSyncRunV2 | None) -> SyncRunInProgress:
    if run is None:  # it finished between the failed insert and this read
        return SyncRunInProgress("run_in_progress", "Another Airtable sync run has just started.")
    started_at = as_utc(run.started_at)
    who = run.started_by_email or "the scheduler"
    return SyncRunInProgress(
        "run_in_progress",
        f"An Airtable sync run is already in progress (run {run.id}, {run.trigger}, started by {who} "
        f"at {started_at.isoformat(timespec='seconds')}).",
        run_id=run.id,
        trigger=run.trigger,
        started_by_email=run.started_by_email,
        started_at=started_at.isoformat(),
    )


def _as_text(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float)):
        return str(value)
    return json.dumps(value, default=str, sort_keys=True)


@dataclass(frozen=True)
class StartedRun:
    """What `start` hands to `launch`: enough to execute without re-reading."""

    run_id: int
    steps: tuple[str, ...]
    dry_run: bool
    # The mode, read once in `start` (the same value is stamped on the run
    # row); see settings_service.RunMode.
    mode: RunMode = RunMode()
    # The admin's "Run again and accept the drop" (plan §3.9, A-b): the
    # `row_drop` of the failed run they answered. The guard lets exactly
    # that through (airtable_reader.check_row_counts). Never set by the
    # schedule.
    accepted_row_drop: dict | None = None


@dataclass
class RunContext:
    """What every step receives (see steps.py for the contract)."""

    db: Session
    run_id: int
    dry_run: bool
    steps: tuple[str, ...]
    snapshot: Snapshot
    config: SyncConfig
    # What one step hands a later step of the same run. A preview writes no
    # scopes, so the Clusters step leaves its would-be cluster scopes here
    # for the Programs step's edges (scopes_step.VIRTUAL_SCOPES).
    state: dict[str, Any] = field(default_factory=dict)
    # The mode at the run's start, and the two review settings (2-way plan
    # §5.1, §5.15): both false in 1-way whatever is stored. No step reads
    # them yet (phases 2W-4 and 2W-9 will).
    sync_mode: str = DEFAULT_SYNC_MODE
    review_scopes: bool = False
    review_assignments: bool = False
    # 2W-5 (2-way plan §5.6.3): the Origin a create would write, per scope
    # type ("cluster" / "program" → the value, or None when the Hub creates
    # no row of that type). A Hub-made program is listed only when its entry
    # is set (`hub_programs_create_off` otherwise).
    scope_origin: dict[str, str | None] = field(default_factory=dict)
    # 2W-9A (§5.17, D23): what this run may send by itself, and which switches
    # are on. Only in a 2-way run (None in 1-way); a preview's has no writer.
    additions: Additions | None = None

    def log(
        self,
        entity: str,
        action: str,
        *,
        airtable_record_id: str | None = None,
        hub_id: int | None = None,
        subject: str | None = None,
        field: str | None = None,
        old_value: Any = None,
        new_value: Any = None,
        actor_email: str | None = None,
    ) -> AirtableSyncLogV2:
        """Add one log row to the run (flushed with the step's next commit).
        In a preview this is the ONLY kind of write allowed. Values that are
        not text are stored as JSON. `actor_email`: only the run's own writes
        to Airtable name one ("sync run", §5.17)."""
        if entity not in ENTITIES:
            raise ValueError(f"Log entity must be one of {', '.join(ENTITIES)}; run-level messages go in the summary.")
        row = AirtableSyncLogV2(
            run_id=self.run_id,
            entity=entity,
            action=action,
            airtable_record_id=airtable_record_id,
            hub_id=hub_id,
            subject=subject,
            field=field,
            old_value=_as_text(old_value),
            new_value=_as_text(new_value),
            actor_email=actor_email,
        )
        self.db.add(row)
        return row

    def commit(self) -> None:
        self.db.commit()


def _scope_origin(settings: Any) -> dict[str, str | None]:
    """RunContext.scope_origin: what a create writes to Origin, per scope
    type, or None when the Hub creates no row of that type. Constants since
    the middleware (MW5): `Hub` for a cluster; for a program only while the
    sink allows creating programs. (`settings` is no longer read.)"""
    value = airtable_writer.ORIGIN_HUB_VALUE
    return {"cluster": value, "program": value if middleware_sink.PROGRAM_CREATE_ENABLED else None}


# Models a preview may write. Anything else in a flush fails the run.
_PREVIEW_WRITABLE = (AirtableSyncLogV2, AirtableSyncRunV2)


def _install_preview_guard(db: Session) -> None:
    """Fail any flush that would write more than log rows. It catches ORM
    writes (including those made by the rbac services, which flush); a step
    issuing raw SQL is on its own, so steps must not, in a preview."""

    @event.listens_for(db, "before_flush")
    def _guard(session: Session, _flush_context, _instances) -> None:
        dirty = [o for o in session.dirty if session.is_modified(o)]
        for obj in (*session.new, *dirty, *session.deleted):
            if not isinstance(obj, _PREVIEW_WRITABLE):
                raise PreviewWriteError(f"A preview tried to write {type(obj).__name__}; previews write only their log.")


def _quiet_rollback(db: Session) -> None:
    """Roll back after a failed run; a broken connection must not stop the
    run row from being closed."""
    try:
        db.rollback()
    except Exception:
        logger.warning("Airtable sync: rollback after a failed run also failed", exc_info=True)


def _thread_executor(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="airtable-sync-run", daemon=True).start()


class _Heartbeat:
    """Bumps the run's `heartbeat_at` every `interval` seconds from its own
    thread and its own short sessions, so a long Airtable read or step keeps
    the run alive. Only touches a row that is still `running`. `model` is the
    row's table: runs, or a bulk job (bulk_jobs.py), which has the same
    `id` / `status` / `heartbeat_at` columns."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        run_id: int,
        interval: float | None,
        model: type = AirtableSyncRunV2,
    ) -> None:
        self._session_factory = session_factory
        self._run_id = run_id
        self._interval = interval
        self._model = model
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self._interval:
            return
        self._thread = threading.Thread(target=self._loop, name=f"airtable-sync-heartbeat-{self._run_id}", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.beat()
            except Exception:  # a missed beat only matters after 5 minutes of them
                logger.warning("Airtable sync run %s: heartbeat failed", self._run_id, exc_info=True)

    def beat(self) -> None:
        db = self._session_factory()
        try:
            db.execute(
                update(self._model)
                .where(self._model.id == self._run_id, self._model.status == "running")
                .values(heartbeat_at=_utc_now())
            )
            db.commit()
        finally:
            db.close()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


class SyncRunner:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        executor: Callable[[Callable[[], None]], None] | None = None,
        source_factory: Callable[[SyncConfig], AirtableSource] | None = None,
        settings_provider: Callable[[], Any] | None = None,
        step_functions: dict[str, Callable[[RunContext], dict]] | None = None,
        heartbeat_interval: float | None = HEARTBEAT_INTERVAL,
        notifier: SyncNotifier | None = None,
        options_reader: Callable[[SyncConfig], list] | None = None,
    ) -> None:
        if session_factory is None:
            from app.db_v2.database import SessionLocalV2

            session_factory = SessionLocalV2
        self.session_factory = session_factory
        self.executor = executor or _thread_executor
        self.source_factory = source_factory or airtable_reader.make_source
        self.settings_provider = settings_provider or get_settings
        self.step_functions = step_functions or STEP_FUNCTIONS
        self.heartbeat_interval = heartbeat_interval
        self.notifier = notifier or SyncNotifier()
        # The Designation options (plan §4, B-1), read with the snapshot when
        # `designations.active(config)`. Tests pass a fake.
        self.options_reader = options_reader or _read_options

    # ── start: take the lock ────────────────────────────────────────────

    def start(
        self,
        db: Session,
        *,
        steps: Iterable[str],
        preview: bool,
        trigger: str | None = None,
        started_by_user_id: int | None = None,
        started_by_email: str | None = None,
        scheduled_slot: datetime | None = None,
        accept_row_drop_run_id: int | None = None,
    ) -> StartedRun:
        """Insert the `running` row in `db`'s transaction (flush, no commit).
        A stale `running` row is first marked `interrupted`; a live one →
        SyncRunInProgress. The caller commits, THEN calls `launch`: the run's
        thread uses its own session and must see the committed row.

        `scheduled_slot`: only the scheduler tick passes it (the slot this
        attempt is for); ck_airtable_sync_runs_scheduled_slot refuses it on a
        manual run or a preview.

        On the losing side of a race the insert hits the unique index; this
        rolls `db` back (so call it before anything else in the transaction)."""
        ordered = order_steps(steps)
        trigger = trigger or ("preview" if preview else "manual")
        now = _utc_now()

        take_sync_lock(db)  # waits for a resolution in progress
        reap_stale(db, now, INTERRUPTED_ERROR)
        current = running_run(db)
        if current is not None:
            raise _in_progress(current)
        # Before the insert: the new row would be the newest run.
        accepted = accepted_row_drop(db, accept_row_drop_run_id) if accept_row_drop_run_id is not None else None

        # Read once: the run row is stamped with this mode, and the run's
        # RunContext carries it (a later change never reaches this run).
        # A missing settings row (a fresh database) reads as the defaults; it
        # is not created here, so a start writes nothing but its run row.
        row = db.get(AirtableSyncSettingsV2, SETTINGS_ROW_ID)
        mode = run_mode(row) if row is not None else RunMode()
        run = AirtableSyncRunV2(
            steps=list(ordered),
            trigger=trigger,
            started_by_user_id=started_by_user_id,
            started_by_email=started_by_email,
            status="running",
            started_at=now,
            heartbeat_at=now,
            scheduled_slot=slot_utc(scheduled_slot) if scheduled_slot is not None else None,
            sync_mode=mode.sync_mode,
        )
        db.add(run)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise _in_progress(running_run(db)) from None
        return StartedRun(run_id=run.id, steps=ordered, dry_run=preview, mode=mode, accepted_row_drop=accepted)

    # ── launch / execute ────────────────────────────────────────────────

    def launch(self, started: StartedRun) -> None:
        """Call after the caller committed `start`'s row. Sends the start
        notifications (advisory), then hands the run to the executor."""
        if not started.dry_run:
            self.notifier.started(self.session_factory, started.run_id)
        try:
            self.executor(lambda: self.execute(started))
        except Exception:
            logger.exception("Airtable sync run %s: could not start its thread", started.run_id)
            self._finish(started.run_id, "failed", {"preview": started.dry_run}, "The run could not be started.")

    def execute(self, started: StartedRun) -> None:
        """The run body. Never raises: every outcome ends in `_finish`."""
        summary: dict[str, Any] = {"preview": started.dry_run, "read": None, "steps": {}}
        status, error = "failed", "The run stopped unexpectedly."
        secret = ""
        heartbeat = _Heartbeat(self.session_factory, started.run_id, self.heartbeat_interval)
        heartbeat.start()
        db = self.session_factory()
        try:
            if started.dry_run:
                _install_preview_guard(db)
            # Settings are read ONCE: the whole run sees one configuration.
            settings = self.settings_provider()
            # Which source the run read from (plan §3.1, R6), recorded even
            # when the rest of the configuration is incomplete.
            try:
                summary["source"] = airtable_reader.sync_source(settings)
            except AirtableSyncConfigError:
                pass
            config = airtable_reader.build_config(settings)
            # In middleware mode this is the middleware's key (R7).
            secret = config.api_key
            # A 2-way run on the middleware source fails before anything is
            # read, while the guard holds (airtable_reader.two_way_source_problem).
            if started.mode.sync_mode == TWO_WAY and config.source == airtable_reader.SOURCE_MIDDLEWARE:
                raise AirtableSyncConfigError(airtable_reader.TWO_WAY_SOURCE_MESSAGE)
            # Snapshot first, fail fast: all four tables read and every
            # required field checked before any step writes anything.
            snapshot = airtable_reader.read_snapshot(self.source_factory(config), config)
            summary["read"] = snapshot.summary()
            summary["designations"] = snapshot.designations()
            # The Designation options, with the snapshot and before any row
            # is used (plan §4.2 step 1): a failed read fails the run.
            options = self.options_reader(config) if designations.active(config) else None
            if options is not None:
                summary["designation_options"] = len(options)
            else:
                # By name, while option ids are stored (the source switched
                # back to direct, or the gate off again): fail before any
                # step, or the name-based fingerprints would supersede every
                # id-based item and forget the remembered answers (§4.1).
                designations.check_ids_unused(db)
            # A table empty, or far below the last succeeded run: fail
            # before any step (plan §3.9 point 3), unless the admin accepted
            # exactly that drop.
            accepted = airtable_reader.check_row_counts(
                snapshot, row_count_reference(db), accepted=started.accepted_row_drop
            )
            if accepted:
                summary["row_drop_accepted"] = accepted
            ctx = RunContext(
                db=db,
                run_id=started.run_id,
                dry_run=started.dry_run,
                steps=started.steps,
                snapshot=snapshot,
                config=config,
                sync_mode=started.mode.sync_mode,
                review_scopes=started.mode.review_scopes,
                review_assignments=started.mode.review_assignments,
                scope_origin=_scope_origin(settings),
                additions=(
                    Additions(
                        run_id=started.run_id, settings=settings, since=started.mode.two_way_since, dry_run=started.dry_run
                    )
                    if started.mode.sync_mode == TWO_WAY
                    else None
                ),
            )
            if options is not None:
                # Base guard, ids filled by name, followed names, the new /
                # removed warnings; the steps resolve through the index.
                index, summary["designation_sync"] = designations.prepare(ctx, options)
                ctx.state[designations.INDEX_STATE] = index
            for step in started.steps:
                summary["current_step"] = step
                self._progress(started.run_id, summary)
                summary["steps"][step] = self.step_functions[step](ctx) or {}
                ctx.commit()
            summary.pop("current_step", None)
            if TRIGGER_STEP in started.steps:
                # MW7: people the sync created who hold nothing once their
                # Program Roles are applied get the default pair. Counted
                # with the Program Roles step (owner, 2026-12-10).
                counts = summary["steps"].setdefault(TRIGGER_STEP, {})
                for k, n in default_check(ctx).items():
                    counts[k] = counts.get(k, 0) + n
                summary["steps"][TRIGGER_STEP] = dict(sorted(counts.items()))
            if options is not None:
                # The run's last step (MW29): mapped roles take their
                # option's name, whatever steps were ticked (decision 2).
                summary["role_renames"] = designations.rename_roles(
                    ctx,
                    options,
                    None if started.dry_run else lambda: self._mark_renames_started(db, started.run_id, summary),
                )
            if ctx.state.get(ACCESS_REMOVED) and not started.dry_run:
                # Once per run: whoever lost edit() keeps no lock (lock_sweep.py).
                summary["locks_released"] = release_unauthorized_locks(db)
            status, error = "succeeded", None
        except RowDropError as exc:
            _quiet_rollback(db)
            summary["row_drop"] = exc.drops  # the Run Log's "accept the drop"
            status, error = "failed", str(exc)
        except (AirtableSyncConfigError, AirtableReadError, PreviewWriteError) as exc:
            _quiet_rollback(db)
            status, error = "failed", str(exc)
        except Exception as exc:
            _quiet_rollback(db)
            logger.exception("Airtable sync run %s failed", started.run_id)
            status, error = "failed", f"Unexpected error ({type(exc).__name__}); details are in the server log."
        finally:
            db.close()
            heartbeat.stop()
            if "current_step" in summary:
                summary["failed_step"] = summary.pop("current_step")
            if error and secret:  # belt and braces: no message should carry it
                error = error.replace(secret, "***")
            self._finish(started.run_id, status, summary, error)

    @staticmethod
    def _mark_renames_started(db: Session, run_id: int, summary: dict) -> None:
        """Before the renames step reads the mappings, in ITS transaction:
        take the sync lock and record `renames_started` on the run row. A
        mapping save takes the same lock, then reads this flag, so it can
        tell whether this run will still see what it saved (plan §4.2,
        "Saving a mapping while a run is going"). No-op lock on SQLite."""
        take_sync_lock(db)
        summary["renames_started"] = True
        db.execute(
            update(AirtableSyncRunV2)
            .where(AirtableSyncRunV2.id == run_id, AirtableSyncRunV2.status == "running")
            .values(summary=copy.deepcopy(summary))
        )

    def _progress(self, run_id: int, summary: dict) -> None:
        """Publish the summary so far (`read`, the finished steps' counts,
        `current_step`) on the run row, so `GET /runs/{id}` shows what a
        running run is doing (the Airtable Sync tab; owner, 2026-10-24).
        Same rules as `_finish`: a fresh session (a preview's own is
        guarded), and only a row still `running`. Advisory: a failed write is
        logged and the run carries on; `_finish` writes the final summary."""
        db = self.session_factory()
        try:
            db.execute(
                update(AirtableSyncRunV2)
                .where(AirtableSyncRunV2.id == run_id, AirtableSyncRunV2.status == "running")
                .values(summary=copy.deepcopy(summary))
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("Airtable sync run %s: could not record its progress", run_id, exc_info=True)
        finally:
            db.close()

    def _finish(self, run_id: int, status: str, summary: dict, error: str | None) -> None:
        """Close the run row from a fresh session (the run's own may be
        broken). Only a row still `running` is touched: one already marked
        `interrupted` by a later start keeps that status, and sends no end
        notification. A closed real run notifies the Hub Admins whose mode
        takes that note (advisory: after the commit, from its own session)."""
        now = _utc_now()
        closed = False
        db = self.session_factory()
        try:
            result = db.execute(
                update(AirtableSyncRunV2)
                .where(AirtableSyncRunV2.id == run_id, AirtableSyncRunV2.status == "running")
                .values(status=status, summary=summary, error=error, finished_at=now, heartbeat_at=now)
            )
            db.commit()
            closed = result.rowcount > 0
            if not closed:
                logger.warning("Airtable sync run %s finished as %s, but its row was no longer running", run_id, status)
        except Exception:
            db.rollback()
            logger.exception("Airtable sync run %s: could not record its end (%s)", run_id, status)
        finally:
            db.close()
        if closed and not summary.get("preview"):
            self.notifier.finished(self.session_factory, run_id)


def _read_options(config: SyncConfig) -> list:
    from app.services.airtable_sync.middleware_source import read_designation_options

    return read_designation_options(config)


def renames_started(run: AirtableSyncRunV2) -> bool:
    return isinstance(run.summary, dict) and bool(run.summary.get("renames_started"))


_default_runner: SyncRunner | None = None


def get_sync_runner() -> SyncRunner:
    """FastAPI dependency; tests override it with an inline runner."""
    global _default_runner
    if _default_runner is None:
        _default_runner = SyncRunner()
    return _default_runner
