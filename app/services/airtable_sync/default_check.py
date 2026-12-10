"""The default (User, Hub) check for people the sync creates
(AI Docs/plan_airtable_middleware_2026-12-10.md §3.6; MW7, MW16; owner
decisions of 2026-12-10, phase A-1).

A person the sync creates (a run, a resolution's "Create new", a bulk job)
is marked at creation: `base["default_check"] = "pending"` on their user
sync record (`UserWriter.apply`, same commit as the new row). The runner
calls `default_check` once per run, after its steps, when the run included
the Program Roles step and no step failed. For every pending record:

  unlinked  the record's `hub_id` is NULL, the row is gone, or the row no
            longer carries this Record ID → "done", nothing given
  deleted   the row is soft-deleted → skipped, the mark stays "pending" (a
            restored person is checked at the next run)
  holds     any assignment, of any source → "done", nothing given
  nothing   the default pair, exactly as `UserWriter.ensure_default` gives
            it (source `airtable_sync`, `managed_assignment_id`,
            `base["default"]`, `assignment_created` with field "default",
            counted as `defaults_assigned`), then "done". An admin's removal
            of an earlier sync-given default stands (`default_removed_by_hub`:
            nothing given, "done"). A missing public pair logs
            `default_unavailable` and the mark stays "pending".

Only what the person holds counts, never why (MW16): pairs that are only
waiting, refused, or held by a person-level item don't delay it. One commit
per person; a refused write (`IntegrityError`, `RbacGraphError`) rolls that
person back, logs `user_error` and leaves the mark "pending".

Preview: nothing is written, the mark included. The would-be new people
(the Users step's `VIRTUAL_USERS` with no id) and the pending people who
hold nothing are checked against what the preview's own steps would give:
the Program Roles step's `PAIRED_PEOPLE` and the Users step's
`DEFAULTED_PEOPLE` (a remembered "Assign default"). The others get the
preview's `assignment_created` row (field "default", no assignment id),
from `ensure_default` in dry-run.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError

from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.user import UserV2
from app.services.airtable_sync.program_roles_step import PAIRED_PEOPLE
from app.services.airtable_sync.users_step import (
    DEFAULT_CHECK,
    DEFAULT_CHECK_DONE,
    DEFAULT_CHECK_PENDING,
    DEFAULTED_PEOPLE,
    VIRTUAL_USERS,
    HubUser,
    UserWriter,
)
from app.services.rbac_assignment_service import public_pair_ids
from app.services.rbac_graph_service import RbacGraphError

if TYPE_CHECKING:
    from app.db_v2.models.airtable_sync import AirtableSyncRecordV2
    from app.services.airtable_sync.runner import RunContext

# The step whose run triggers the check.
TRIGGER_STEP = "program_roles"


def _holds_any(db, user_id: int) -> bool:
    return db.query(RoleAssignmentV2.id).filter(RoleAssignmentV2.user_id == user_id).first() is not None


class _Check:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.writer = UserWriter(ctx.db, ctx.log, dry_run=ctx.dry_run, run_id=ctx.run_id)
        self.counts: Counter[str] = Counter()
        self.paired: set[str] = set(ctx.state.get(PAIRED_PEOPLE, ())) if ctx.dry_run else set()
        self.defaulted: set[str] = set(ctx.state.get(DEFAULTED_PEOPLE, ())) if ctx.dry_run else set()

    def pending(self) -> list[tuple[str, int]]:
        """(Record ID, record id) of every pending record, in record order."""
        return sorted(
            (
                (rid, record.id)
                for rid, record in self.writer.records.items()
                if isinstance(record.base, dict) and record.base.get(DEFAULT_CHECK) == DEFAULT_CHECK_PENDING
            ),
            key=lambda x: x[1],
        )

    def _close(self, record: AirtableSyncRecordV2, managed: int | None) -> None:
        """Turn the mark to "done" (a real run only), recording a default
        the check just gave."""
        if self.ctx.dry_run:
            return
        base = dict(record.base or {})
        if managed is not None:
            base["default"] = True  # the sync gave it (D3: never silently removed)
            record.managed_assignment_id = managed
        base[DEFAULT_CHECK] = DEFAULT_CHECK_DONE
        record.base = base

    def check_record(self, rid: str) -> None:
        writer = self.writer
        record = writer.records.get(rid)
        if record is None or not isinstance(record.base, dict) or record.base.get(DEFAULT_CHECK) != DEFAULT_CHECK_PENDING:
            return
        user = self.db.get(UserV2, record.hub_id) if record.hub_id is not None else None
        if user is None or user.airtable_record_id != rid:
            self._close(record, None)  # unlinked or gone: nothing to give
            return
        if user.is_deleted:
            return  # skipped; checked again after a restore
        if _holds_any(self.db, user.id) or rid in self.paired or rid in self.defaulted:
            self._close(record, None)
            return
        hu = writer.index.by_id.get(user.id) or HubUser(
            id=user.id, name=user.name or "", work_email=user.work_email, alias_email=user.alias_email, record_id=rid
        )
        if writer.default_removed_by_hub(rid, hu):
            self._close(record, None)  # the admin's removal stands
            return
        if public_pair_ids(self.db) is None:
            # Owner, 2026-12-10: the mark waits for the pair. Logged here,
            # once, as `ensure_default` would; nothing is given.
            writer.log("default_unavailable", airtable_record_id=rid, hub_id=hu.id, subject=hu.name)
            return
        managed = writer.ensure_default(rid, hu)
        if self.ctx.dry_run:
            return  # a preview writes nothing, the mark included
        if managed is None:
            return  # nothing was given, for a reason not foreseen here: waits
        self._close(record, managed)

    def refused(self, exc: Exception, rid: str) -> None:
        self.db.rollback()
        self.writer.reload()
        self.counts["errors"] += 1
        code = getattr(exc, "code", type(exc).__name__)
        message = getattr(exc, "message", None) or str(getattr(exc, "orig", exc))
        self.writer.log("user_error", airtable_record_id=rid, old_value=code, new_value=message[:500])
        self.ctx.commit()

    def would_be_new(self) -> None:
        """Preview: the people this preview would create."""
        for rid, hu in sorted(self.ctx.state.get(VIRTUAL_USERS, {}).items()):
            if hu.id is not None or rid in self.paired or rid in self.defaulted:
                continue  # linked in the preview, or given something
            self.writer.ensure_default(rid, hu)
        self.ctx.commit()

    def run(self) -> dict:
        if self.ctx.dry_run:
            self.would_be_new()
        for rid, _ in self.pending():
            try:
                self.check_record(rid)
            except (IntegrityError, RbacGraphError) as exc:
                self.refused(exc, rid)
                continue
            self.ctx.commit()
        out = dict(self.counts)
        if self.writer.counts["defaults_assigned"]:
            out["defaults_assigned"] = self.writer.counts["defaults_assigned"]
        return out


def default_check(ctx: RunContext) -> dict:
    """Run the check (see the module doc). Returns its counts:
    `defaults_assigned`, and `errors` for refused writes."""
    return _Check(ctx).run()
