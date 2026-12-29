"""Additions made in the Hub, sent by the run itself (2-way plan §5.17, D16;
phase 2W-9A).

A real 2-way run writes what an admin ADDED in the Hub after 2-way was
switched on (`two_way_since`): clusters and programs, cluster links,
assignments. And every person whose "Sync to Airtable" is on, whenever they
were made (middleware plan MW55: "on" is an admin's own decision, so
`is_new` is not asked). Edits, deletions, moves and put-backs stay clicks.
Each write goes through the very core its Accept Hub click uses
(two_way.send_*), with the run as the actor.

`Additions` is one run's state, on `RunContext.additions`: None in 1-way (so
nothing is listed and nothing written), and in a preview it has no writer.

  automatic   `created_at` after `two_way_since` (NULL: nothing is), and none
              of the item-instead cases; the step decides and hands over
              `Addition`s once its normal work is committed
  limit       AIRTABLE_SYNC_AUTO_ADD_MAX attempts per table and run, oldest
              first, simulated ones included (owner, 2026-11-25); the rest are
              `additions_deferred`
  commit      one per write, so a later failure of the step keeps the record
  refused     that addition becomes its item, with the reason
              (`payload.refused`). A run leaves it alone from then on: only
              Accept Hub retries it, until the thing itself changes (its
              fingerprint), since nothing was sent (owner, 2026-11-25)
  general     (the middleware unreachable, busy, failing or refusing the
              key, not configured, writes switched off; 2-way refused for
              the sync's source) stops the run's writes, not the run:
              `airtable_auto_write_stopped`
  unknown     a create whose answer never arrived (`outcome_unknown`): the
              step's transaction is rolled back, then the marker is written
              in its own commit (`sent_markers`), so the thing is never sent
              again by itself. No item is raised for it: it is pending until
              a later run tells. It stops the run's writes too when the
              middleware itself did not answer (`middleware_sink.stops_job`)
  D23         `live()` says whether a table's switch is on, so a step can tell
              a simulated entry that must come back as its item. Not for a
              person whose setting is on: once live, the run creates them
              (MW56; users_step.hub_added decides it)
  preview     lists what a run would send, up to the limit. People are ALL
              listed, those over the limit marked "later run", so an admin
              sees everyone who is on before switching creation on
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import AirtableSyncItemV2
from app.services.airtable_sync import airtable_reader, middleware_sink, sent_markers, two_way
from app.services.airtable_sync.airtable_writer import SIMULATED, WRITTEN, AirtableWriter, write_modes
from app.services.airtable_sync.items import NOT_REMEMBERED, fingerprint
from app.services.airtable_sync.settings_service import AirtableSyncError

if TYPE_CHECKING:
    from app.services.airtable_sync.items import ItemBook
    from app.services.airtable_sync.runner import RunContext

logger = logging.getLogger(__name__)

AUTO_ADD_MAX_SETTING = "AIRTABLE_SYNC_AUTO_ADD_MAX"
DEFAULT_AUTO_ADD_MAX = 25


def _as_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def stops_writes(exc: BaseException) -> bool:
    """Whether a failed addition stops every further write of the run (once,
    `airtable_auto_write_stopped`) instead of becoming its own refused item:
    the sink's rule (a general failure, or a write the middleware did not
    answer properly), and 2-way refused for the sync's source
    (`two_way.make_writer`), which holds for every addition alike."""
    if middleware_sink.stops_job(exc):
        return True
    return isinstance(exc, AirtableSyncError) and exc.code == airtable_reader.TWO_WAY_SOURCE_CODE


@dataclass
class Addition:
    """One automatic addition. `send(get_writer, log, actor)` is the click's
    own core; `ask(payload)` raises the item it becomes when it can't go."""

    table: str  # the write target: clusters / programs / program_roles / users
    created_at: datetime
    order: int
    entity: str
    rid: str
    kind: str
    field: str
    subject: str | None
    hub_id: int | None
    payload: dict
    send: Callable[[Callable[[], AirtableWriter], Callable[..., Any], two_way.Actor], dict]
    ask: Callable[[dict], Any]


class Additions:
    def __init__(self, *, run_id: int, settings: Any, since: datetime | None, dry_run: bool) -> None:
        self.settings = settings
        self.since = _as_utc(since)
        self.dry_run = dry_run
        self.actor = two_way.Actor.run(run_id)
        self.modes = write_modes(settings)
        limit = getattr(settings, AUTO_ADD_MAX_SETTING, None)
        self.limit = DEFAULT_AUTO_ADD_MAX if limit is None else max(int(limit), 0)
        self.used: Counter[str] = Counter()  # attempts, per table
        self.stopped: str | None = None  # the general failure's code
        self._writer: AirtableWriter | None = None

    # ── what a step asks ────────────────────────────────────────────────

    def live(self, switch: str) -> bool:
        """Whether a table's switch is on ("scopes" / "users" / "program_roles")."""
        return self.modes.get(switch) == "live"

    def reopened(self, entry: Any, switch: str) -> bool:
        """D23: sent while the switch was off, and it is on now. The entry
        stays (so the thing is never sent by a run) and its item is raised."""
        return isinstance(entry, dict) and sent_markers.is_simulated(entry) and not entry.get("kept") and self.live(switch)

    def is_new(self, created_at: datetime | None) -> bool:
        """Made after 2-way was switched on. Older is the backlog."""
        return self.since is not None and created_at is not None and _as_utc(created_at) > self.since

    def refusal(self, book: ItemBook, rid: str, kind: str, inputs: Any, field: str = "") -> dict | None:
        """Why an earlier run's write of this very thing was refused: the
        reason on its open item, as long as the thing has not changed."""
        item = book.open_item(rid, kind, field)
        refused = (item.payload or {}).get("refused") if item is not None else None
        return refused if isinstance(refused, dict) and item.fingerprint == fingerprint(kind, inputs) else None

    def writer(self) -> AirtableWriter:
        """One writer per run, with the run's retry profile."""
        if self.dry_run:
            raise RuntimeError("A preview never writes to Airtable.")
        if self._writer is None:
            self._writer = two_way.make_writer(self.settings, profile=middleware_sink.PROFILE_RUN)
        return self._writer

    # ── sending ─────────────────────────────────────────────────────────

    def send_all(self, step: Any, additions: list[Addition]) -> None:
        """Send one step's additions, oldest first. The step's normal work
        is committed already. `step`: ctx, book, counts, commit() and
        reload() (roll back, forget the items opened since, read again)."""
        for a in sorted(additions, key=lambda a: (_as_utc(a.created_at), a.order)):
            if self.stopped is not None or self.used[a.table] >= self.limit:
                step.counts["additions_deferred"] += 1
                if self.dry_run and a.table == two_way.USERS_TABLE:
                    self._would_write(step, a, later=True)
                if step.book.open_item(a.rid, a.kind, a.field) is not None:
                    a.ask(a.payload)  # an item that was open stays, until it is sent
                continue
            self.used[a.table] += 1
            if self.dry_run:
                step.counts["additions_would_send"] += 1
                self._would_write(step, a)
                continue
            self._send(step, a)
        step.commit()

    def _would_write(self, step: Any, a: Addition, *, later: bool = False) -> None:
        """A preview's row: `old_value` says whether the write would be live
        or simulated. `later`: it is over the limit of one run."""
        mode = "live" if self._table_live(a.table) else "simulated"
        step.ctx.log(
            a.entity, f"would_write_{a.kind}", airtable_record_id=a.rid, hub_id=a.hub_id, subject=a.subject,
            field=a.field or None, old_value=f"{mode}, later run" if later else mode, new_value=a.payload,
        )

    def _table_live(self, table: str) -> bool:
        return self.live(table if table in ("program_roles", two_way.USERS_TABLE) else "scopes")

    def _send(self, step: Any, a: Addition) -> None:
        ctx: RunContext = step.ctx

        def log(entity: str, action: str, **kw: Any) -> None:
            ctx.log(entity, action, **kw, actor_email=self.actor.by)

        try:
            out = a.send(self.writer, log, self.actor)
        except AirtableSyncError as exc:
            step.reload()
            self._failed(step, a, exc)
            return
        except Exception as exc:  # never fails the run; the duplicate checks cover a half-done write
            logger.exception("Airtable sync run %s: an addition could not be sent", ctx.run_id)
            step.reload()
            self._stop(step, a, "unexpected_error", type(exc).__name__)
            return
        status = out.get("write")
        if status == WRITTEN:
            step.counts["additions_sent"] += 1
        elif status == SIMULATED:
            step.counts["additions_simulated"] += 1
        step.book.close(a.rid, a.kind, a.field)
        step.commit()

    def _failed(self, step: Any, a: Addition, exc: AirtableSyncError) -> None:
        """After `step.reload()` (the addition's transaction is rolled back)."""
        if exc.code == middleware_sink.OUTCOME_UNKNOWN and exc.after_rollback is not None:
            # The row may exist. Its marker goes in its own commit; nothing
            # is asked (it is pending), and it is never sent again by itself.
            exc.after_rollback(step.ctx.db)
            step.counts["additions_failed"] += 1
            if middleware_sink.stops_job(exc):  # the middleware did not answer: no further write this run
                self.stopped = exc.code
                self._log(step, a, "airtable_auto_write_stopped", exc.code, exc.message)
            step.commit()
            return
        if stops_writes(exc):
            self._stop(step, a, exc.code, exc.message)
            return
        if exc.code == "item_stale" and exc.details.get("side") != "airtable":
            # The Hub changed under the run: the next one decides afresh.
            step.counts["additions_deferred"] += 1
            self._log(step, a, "addition_hub_changed", exc.code, exc.message)
            if step.book.open_item(a.rid, a.kind, a.field) is not None:
                a.ask(a.payload)
            step.commit()
            return
        step.counts["additions_failed"] += 1
        self._log(step, a, "airtable_auto_write_refused", exc.code, exc.message)
        a.ask({**a.payload, "refused": {"code": exc.code, "message": exc.message, "run_id": step.ctx.run_id}})
        step.commit()

    def _stop(self, step: Any, a: Addition, code: str, message: str) -> None:
        self.stopped = code
        step.counts["additions_failed"] += 1
        self._log(step, a, "airtable_auto_write_stopped", code, message)
        if step.book.open_item(a.rid, a.kind, a.field) is not None:
            a.ask(a.payload)
        step.commit()

    def _log(self, step: Any, a: Addition, action: str, code: str, message: str) -> None:
        step.ctx.log(
            a.entity, action, airtable_record_id=a.rid, hub_id=a.hub_id, subject=a.subject, field=a.field or None,
            old_value=code, new_value=message[:500], actor_email=self.actor.by,
        )


# ---------------------------------------------------------
# What was decided once is never automatic again
# ---------------------------------------------------------


def _answered(db: Session, kinds: tuple[str, ...]) -> Any:
    return db.query(AirtableSyncItemV2).filter(
        AirtableSyncItemV2.kind.in_(kinds),
        AirtableSyncItemV2.status == "resolved",
        AirtableSyncItemV2.resolution.notin_(NOT_REMEMBERED),
    )


def kept_scopes(db: Session) -> set[int]:
    """Scopes an admin kept as Hub-only after Airtable deleted them. The
    answered item is the marker: "Keep as Hub-only" clears the scope's and
    the record's ids, so nothing else tells such a scope from a new one."""
    return {
        hub_id
        for (hub_id,) in _answered(db, ("scope_deleted",))
        .filter(AirtableSyncItemV2.resolution == "keep_hub_only")
        .with_entities(AirtableSyncItemV2.hub_id)
        if hub_id is not None
    }


def asked_assignments(db: Session, *kinds: str) -> set[int]:
    """Assignments an admin answered `assignment_hub_added` about once
    (whatever program or role they had then; owner, 2026-11-25), or kept
    after Airtable dropped them (`assignment_removed`): the marker on the
    pair's record doesn't follow one moved to another program."""
    out: set[int] = set()
    for (payload,) in _answered(db, kinds).with_entities(AirtableSyncItemV2.payload):
        for a in [*((payload or {}).get("assignments") or []), (payload or {}).get("assignment")]:
            if isinstance(a, dict) and isinstance(a.get("assignment_id"), int):
                out.add(a["assignment_id"])
    return out


__all__ = [
    "Addition", "Additions", "AUTO_ADD_MAX_SETTING", "DEFAULT_AUTO_ADD_MAX", "asked_assignments", "kept_scopes", "stops_writes",
]
