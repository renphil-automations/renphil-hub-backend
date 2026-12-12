"""Roles follow the Designation options (AI Docs/plan_airtable_middleware_
2026-12-10.md §4, Part B; phase B-1).

Every run in middleware mode, with the options gate on, reads the Program
Roles "Designation" options as (id, name) with its snapshot
(`middleware_source.read_designation_options`). Then:

  prepare       before any step: the base guard (stored ids, none offered →
                the run fails), ids filled by name on mappings that have
                none, a renamed option's name followed by its mapping, the
                `designation_added` / `designation_removed` warnings, and
                the `DesignationIndex` the steps resolve through
  rename_roles  the run's LAST step (after the default check): re-reads the
                mappings and gives every mapped role its option's current
                name (MW29), or raises `role_not_renamed`. A preview only
                logs (`would_rename_role`).

`DesignationIndex.resolve(name)` is the one place a Designation name is
matched (plan §4.2 step 2): name → option id → mapping, falling back to the
mapping's name when no option has that name. Without options (direct mode,
or the gate off) it matches by name exactly as before B.

Decided by the owner on 2026-12-12: B works in middleware mode only (direct
mode stays by name and fills no ids, decision 4); a name is matched exactly
first, then case-insensitively when one option fits, and a name two options
share is ambiguous (its rows are held, decision 7); the renames run on every
real run whose steps all finished, whatever steps were ticked (decision 2);
`DESIGNATION_OPTIONS_READY` gates all of it until the options endpoint is
deployed (decision 15).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import AirtableDesignationMappingV2
from app.db_v2.models.role import RoleV2
from app.services import rbac_service
from app.services.airtable_sync.airtable_reader import SOURCE_MIDDLEWARE, AirtableReadError, SyncConfig
from app.services.airtable_sync.items import ItemBook
from app.services.airtable_sync.middleware_source import DesignationOption
from app.services.airtable_sync.settings_service import normalize_designation
from app.services.rbac_graph_service import RbacGraphError

if TYPE_CHECKING:
    from app.services.airtable_sync.runner import RunContext

ENTITY = "designation"
# The options gate (owner, 2026-12-12, decision 15). OFF until the options
# endpoint is deployed and its real path and shape are in the adapter
# (follow-up b): while off, no run reads the options and nothing in this
# module runs; the mapping screen keeps the A-c stopgap. The role-name guard,
# the save rules and the CASCADE do not depend on it.
DESIGNATION_OPTIONS_READY = False
# ctx.state key: the run's DesignationIndex, for the Users and Program Roles steps.
INDEX_STATE = "designation_index"

BASE_MISMATCH = "The Designation options don't match the stored ones. Is the sync pointed at a different base?"
# A run that matches by name while option ids are stored (`check_ids_unused`).
# Text proposed in the B-1 review, not approved by the owner yet.
IDS_STORED_NOT_READ = (
    "Designation option ids are stored, but this run does not read the Designation options. "
    "Was the sync switched back to reading Airtable directly? Clear the stored ids before running the sync."
)
ROLE_NAME_MAX = 255  # roles.name


def active(config: SyncConfig) -> bool:
    """Whether a run with this configuration reads the options."""
    return DESIGNATION_OPTIONS_READY and config.source == SOURCE_MIDDLEWARE


def gate_open() -> bool:
    return DESIGNATION_OPTIONS_READY


# ---------------------------------------------------------
# Resolving a Designation name
# ---------------------------------------------------------


@dataclass(frozen=True)
class MappingView:
    """A mapping as this run sees it (with the id it was given by name,
    even in a preview that writes nothing)."""

    id: int
    designation: str
    action: str
    role_id: int | None
    choice_id: str | None

    @property
    def key(self) -> str:
        """The item key: the option id, or the row for a mapping that never
        matched an option."""
        return self.choice_id or f"mapping:{self.id}"


@dataclass(frozen=True)
class Resolution:
    option_id: str | None = None
    # Two options share this name (ignoring case): it can't be resolved.
    ambiguous: bool = False
    action: str | None = None
    role_id: int | None = None


def _view(row: AirtableDesignationMappingV2) -> MappingView:
    return MappingView(row.id, row.designation, row.action, row.role_id, row.choice_id)


class DesignationIndex:
    """Name → option id → mapping. `options` None: by name only (direct
    mode or the gate off), exactly as before B."""

    def __init__(self, mappings: list[MappingView], options: list[DesignationOption] | None) -> None:
        self.by_id_mode = options is not None
        self.options = {o.id: o for o in options or ()}
        self._exact: dict[str, list[str]] = {}
        self._fold: dict[str, list[str]] = {}
        for o in options or ():
            self._exact.setdefault(o.name, []).append(o.id)
            self._fold.setdefault(normalize_designation(o.name), []).append(o.id)
        self.mappings = list(mappings)
        self._by_choice = {m.choice_id: m for m in mappings if m.choice_id}
        self._by_name = {normalize_designation(m.designation): m for m in mappings}

    @classmethod
    def from_db(cls, db: Session) -> DesignationIndex:
        """By name, from the stored mappings (no options read)."""
        return cls([_view(m) for m in db.query(AirtableDesignationMappingV2)], None)

    def option_for(self, name: str | None) -> tuple[str | None, bool]:
        """(option id, ambiguous): the exact trimmed name first, then the
        name ignoring case when exactly one option fits."""
        trimmed = (name or "").strip()
        if not trimmed:
            return None, False
        for found in (self._exact.get(trimmed, ()), self._fold.get(normalize_designation(trimmed), ())):
            if len(found) == 1:
                return found[0], False
            if len(found) > 1:
                return None, True
        return None, False

    def resolve(self, name: str | None) -> Resolution:
        norm = normalize_designation(name or "")
        if self.by_id_mode:
            option_id, ambiguous = self.option_for(name)
            if ambiguous:
                return Resolution(ambiguous=True)
            if option_id is not None:
                m = self._by_choice.get(option_id)
                return Resolution(option_id, False, m.action if m else None, m.role_id if m else None)
        m = self._by_name.get(norm)
        return Resolution(None, False, m.action if m else None, m.role_id if m else None)


def fingerprint_forms(option_id: str | None, by_id: dict, by_name: dict) -> tuple[dict, dict | None]:
    """(inputs, legacy_inputs) for ItemBook.raise_item: the id-based inputs
    with the name-based ones as the alias when the Designation resolved to
    an option; today's name-based inputs alone when it did not."""
    return (by_id, by_name) if option_id is not None else (by_name, None)


# ---------------------------------------------------------
# Linking mappings to options
# ---------------------------------------------------------


@dataclass
class _Link:
    row: AirtableDesignationMappingV2
    choice_id: str | None
    designation: str
    last_seen_name: str | None
    filled: bool
    blocked_name: str | None  # the option's new name, taken by another mapping


def _link(rows: list[AirtableDesignationMappingV2], options: list[DesignationOption]) -> list[_Link]:
    """What each mapping becomes this run: an id filled by name (once, when
    it has none and exactly one option fits), and the option's current name
    followed. A name another mapping holds when the run starts is not taken
    (the case-insensitive unique index): that mapping keeps its text and
    `blocked_name` says why; matching by id is unaffected."""
    probe = DesignationIndex([], options)
    offered = {o.id: o for o in options}
    taken_ids = {r.choice_id for r in rows if r.choice_id}
    names_at_start = {normalize_designation(r.designation): r.id for r in rows}
    claimed: set[str] = set()
    out = []
    for r in rows:
        choice_id, designation, last, filled, blocked = r.choice_id, r.designation, r.last_seen_name, False, None
        if choice_id is None:
            option_id, _ambiguous = probe.option_for(r.designation)
            if option_id is not None and option_id not in taken_ids:
                choice_id, filled = option_id, True
                taken_ids.add(option_id)
        if choice_id is not None and choice_id in offered:
            name = offered[choice_id].name
            last = name
            if designation != name:
                norm = normalize_designation(name)
                owner = names_at_start.get(norm)
                if norm not in claimed and (owner is None or owner == r.id):
                    claimed.add(norm)
                    designation = name
                else:
                    blocked = name
        out.append(_Link(r, choice_id, designation, last, filled, blocked))
    return out


def _apply_links(ctx: RunContext, links: list[_Link], counts: Counter, *, quiet: bool = False) -> list[MappingView]:
    """Log (and, in a real run, write) what `_link` decided; the views the
    index is built from. `quiet`: compute only (a preview's renames step,
    whose `prepare` already logged the same links)."""
    views = []
    for link in links:
        r = link.row
        if quiet:
            views.append(MappingView(r.id, link.designation, r.action, r.role_id, link.choice_id))
            continue
        if link.filled:
            counts["ids_filled"] += 1
            ctx.log(
                ENTITY,
                "designation_id_filled",
                airtable_record_id=link.choice_id,
                subject=r.designation,
                new_value={"mapping_id": r.id, "designation": r.designation},
            )
        if link.designation != r.designation:
            counts["designations_renamed"] += 1
            ctx.log(
                ENTITY,
                "designation_renamed",
                airtable_record_id=link.choice_id,
                subject=link.designation,
                old_value=r.designation,
                new_value=link.designation,
            )
        # Logged once, when the option's new name is first seen.
        if link.blocked_name is not None and r.last_seen_name != link.blocked_name:
            counts["designations_not_renamed"] += 1
            ctx.log(
                ENTITY,
                "designation_name_taken",
                airtable_record_id=link.choice_id,
                subject=r.designation,
                old_value=r.designation,
                new_value=link.blocked_name,
            )
        if not ctx.dry_run and (r.choice_id, r.designation, r.last_seen_name) != (
            link.choice_id,
            link.designation,
            link.last_seen_name,
        ):
            r.choice_id = link.choice_id
            r.designation = link.designation
            r.last_seen_name = link.last_seen_name
        views.append(MappingView(r.id, link.designation, r.action, r.role_id, link.choice_id))
    if not ctx.dry_run:
        ctx.db.flush()
    return views


# ---------------------------------------------------------
# Before the steps
# ---------------------------------------------------------


def check_base(rows: list[AirtableDesignationMappingV2], options: list[DesignationOption]) -> None:
    """At least one stored id, and none of them offered: the sync reads
    another base (plan §4.1). Fails the run before anything is written."""
    stored = {r.choice_id for r in rows if r.choice_id}
    if stored and not stored & {o.id for o in options}:
        raise AirtableReadError(BASE_MISMATCH)


def check_ids_unused(db: Session) -> None:
    """For a run that does NOT read the options (direct mode, or the gate
    off): fail it when option ids are stored (plan §4.1: a database
    "switched back to the direct source"). Such a run matches by name, and
    the name-based fingerprints it would hash match none of the id-based
    ones the earlier runs stored: every such open item would be superseded
    and the admins' remembered answers forgotten. The reset script clears
    the ids and puts the name-based fingerprints back; the run then matches
    by name as before B. Fails the run before anything is written."""
    stored = (
        db.query(AirtableDesignationMappingV2.id).filter(AirtableDesignationMappingV2.choice_id.isnot(None)).first()
    )
    if stored is not None:
        raise AirtableReadError(IDS_STORED_NOT_READ)


def prepare(ctx: RunContext, options: list[DesignationOption]) -> tuple[DesignationIndex, dict]:
    """The base guard, the ids, the followed names, the new / removed
    warnings. Commits (a preview writes only log rows). Returns the index
    the steps resolve through and the counts for `summary["designation_sync"]`."""
    db = ctx.db
    rows = db.query(AirtableDesignationMappingV2).order_by(AirtableDesignationMappingV2.id).all()
    check_base(rows, options)
    counts: Counter = Counter(options=len(options))
    views = _apply_links(ctx, _link(rows, options), counts)
    offered = {o.id: o for o in options}
    roles = {i: n for i, n in db.query(RoleV2.id, RoleV2.name)}

    book = ItemBook(ctx, ENTITY)
    kinds = ("designation_added", "designation_removed")
    for rid in book.open_record_ids():
        book.evaluate(rid, kinds)  # an option or mapping gone since: closed
    mapped = {v.choice_id for v in views if v.choice_id}
    for o in options:
        book.evaluate(o.id, kinds)
        if o.id not in mapped:
            book.raise_item(
                o.id,
                "designation_added",
                inputs={"choice_id": o.id},
                payload={"choice_id": o.id, "name": o.name},
                subject=o.name,
            )
    for v in views:
        book.evaluate(v.key, kinds)
        if v.choice_id is not None and v.choice_id in offered:
            continue
        book.raise_item(
            v.key,
            "designation_removed",
            inputs={"choice_id": v.choice_id} if v.choice_id else {"mapping_id": v.id},
            payload={
                "mapping_id": v.id,
                "designation": v.designation,
                "choice_id": v.choice_id,
                "action": v.action,
                "role_id": v.role_id,
                "role_name": roles.get(v.role_id),
                # option_gone: its option was offered once; no_option: it
                # never matched one (by name).
                "reason": "option_gone" if v.choice_id else "no_option",
            },
            subject=v.designation,
            hub_id=v.role_id,
        )
    counts.update(book.finish())
    ctx.commit()
    book.committed()
    return DesignationIndex(views, options), dict(sorted(counts.items()))


# ---------------------------------------------------------
# The run's last step: roles take their option's name
# ---------------------------------------------------------


def rename_roles(
    ctx: RunContext,
    options: list[DesignationOption],
    mark_started: Callable[[], None] | None = None,
) -> dict:
    """Give every mapped role its option's current name (MW29). Re-reads the
    mappings, so a mapping saved during the run is renamed if the save
    committed before this step read them. `mark_started` (a real run only)
    takes the sync lock and records `renames_started` on the run row in the
    SAME transaction as that read; the commit below releases the lock (the
    save takes it too, so its "which run renames" answer is exact).

    A rename is not done, and `role_not_renamed` says why, when another role
    has the name (`name_taken`), the role is a system or the public role
    (`system_role`) or the name is too long (`too_long`). Renames are retried
    while any succeeds, so a name freed in the same run can be taken; a true
    swap stays `name_taken`. A mapping whose option is gone, or that never
    matched one, is not renamed. Returns the counts for
    `summary["role_renames"]`."""
    db, dry = ctx.db, ctx.dry_run
    if mark_started is not None and not dry:
        mark_started()
    counts: Counter = Counter()
    rows = db.query(AirtableDesignationMappingV2).order_by(AirtableDesignationMappingV2.id).all()
    views = _apply_links(ctx, _link(rows, options), counts, quiet=dry)
    ctx.commit()  # releases the lock taken by mark_started
    offered = {o.id: o for o in options}
    roles = {r.id: (r.name, bool(r.is_system), bool(r.is_public)) for r in db.query(RoleV2)}
    names = {i: meta[0] for i, meta in roles.items()}

    book = ItemBook(ctx, ENTITY)
    kind = ("role_not_renamed",)
    for rid in book.open_record_ids():
        book.evaluate(rid, kind)
    pending: list[tuple[MappingView, str]] = []
    for v in views:
        book.evaluate(v.key, kind)
        if v.action != "role" or v.role_id not in roles or v.choice_id not in offered:
            continue
        target = offered[v.choice_id].name
        if names[v.role_id] != target:
            pending.append((v, target))

    left: list[tuple[MappingView, str, str, int | None]] = []
    progress = True
    while pending and progress:
        progress, left = False, []
        for v, target in pending:
            _name, is_system, is_public = roles[v.role_id]
            holder = next((i for i, n in names.items() if n == target and i != v.role_id), None)
            reason = (
                "system_role" if is_system or is_public
                else "too_long" if len(target) > ROLE_NAME_MAX
                else "name_taken" if holder is not None
                else None
            )
            if reason is None and not dry:
                try:
                    rbac_service.update_role(
                        db, v.role_id, name=target, description=None, depth=None,
                        description_provided=False, follow_designation=True,
                    )
                    db.commit()
                except (IntegrityError, RbacGraphError):  # taken meanwhile
                    db.rollback()
                    reason = "name_taken"
            if reason is not None:
                left.append((v, target, reason, holder))
                continue
            old = names[v.role_id]
            names[v.role_id] = target
            progress = True
            counts["would_rename" if dry else "roles_renamed"] += 1
            ctx.log(
                ENTITY,
                "would_rename_role" if dry else "role_renamed",
                airtable_record_id=v.choice_id,
                hub_id=v.role_id,
                subject=target,
                field="name",
                old_value=old,
                new_value=target,
            )
        pending = [(v, target) for v, target, _r, _h in left]

    for v, target, reason, holder in left:
        counts["roles_not_renamed"] += 1
        book.raise_item(
            v.key,
            "role_not_renamed",
            inputs={"choice_id": v.choice_id, "name": target, "reason": reason},
            payload={
                "mapping_id": v.id,
                "choice_id": v.choice_id,
                "designation": target,
                "role_id": v.role_id,
                "role_name": names.get(v.role_id),
                "wanted_name": target,
                "reason": reason,
                "held_by_role_id": holder,
                "held_by_role_name": names.get(holder) if holder is not None else None,
            },
            subject=target,
            hub_id=v.role_id,
        )
    counts.update(book.finish())
    ctx.commit()
    book.committed()
    return dict(sorted(counts.items()))


# ---------------------------------------------------------
# The mapping screen and the save
# ---------------------------------------------------------


def pending_renames(db: Session) -> list[dict]:
    """Every `role` mapping whose role's name differs from its Designation
    (the option's name as last seen, else the mapping's text): what a real
    run will rename, if the option still has that name then."""
    names = {i: n for i, n in db.query(RoleV2.id, RoleV2.name)}
    out = []
    for m in db.query(AirtableDesignationMappingV2).order_by(AirtableDesignationMappingV2.id):
        wanted = m.last_seen_name or m.designation
        if m.action != "role" or m.role_id not in names or names[m.role_id] == wanted:
            continue
        out.append({"mapping_id": m.id, "role_id": m.role_id, "role_name": names[m.role_id], "new_name": wanted})
    return out


def screen_state(mappings: list[dict], options: list[DesignationOption]) -> tuple[dict[int, bool], list[str]]:
    """For the mapping screen once the options are read: per mapping id,
    whether it is stale (its option is gone, or no option has its name),
    and the options no mapping covers (by id, or by name for a mapping the
    next run will link)."""
    probe = DesignationIndex([], options)
    offered = {o.id for o in options}
    covered: set[str] = set()
    stale: dict[int, bool] = {}
    for m in mappings:
        option_id = m.get("choice_id")
        if option_id is None:
            option_id, _ambiguous = probe.option_for(m["designation"])
        stale[m["id"]] = option_id is None or option_id not in offered
        if option_id is not None:
            covered.add(option_id)
    return stale, [o.name for o in options if o.id not in covered]


def as_payload(options: list[DesignationOption]) -> list[dict[str, Any]]:
    return [{"id": o.id, "name": o.name} for o in options]
