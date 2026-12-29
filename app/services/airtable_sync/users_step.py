"""The Users step (plan v2 §3.1 K2/M7, §3.4 A5, §3.5, §7, §8 step 5; v1
plan §5.3.1–§5.3.8).

Per Airtable Users record, one transaction:

  M7       the Record ID, or either email, hits a SOFT-DELETED `users` row
           → skipped quietly (`skipped_deleted_in_hub`): no item, no write.
           The sync reads `users.is_deleted` and never writes it.
  validate `no_work_email`; `duplicate_work_email` (every record sharing the
           address is held). "—" items, no buttons.
  match    K2 among non-deleted rows: Record ID → Work Email → Alias Email
           (each checked against both email columns) → a unique exact name
           (trimmed, case-insensitive) among rows with no Record ID.
             several rows by email → `ambiguous_match` (Link to X / Skip:
               Create new would collide with their emails; owner 2026-10-22)
             several rows by name  → `ambiguous_match` (Link to X / Create
               new / Skip; owner 2026-10-22)
             the email's row is linked to ANOTHER Record ID → `email_taken`
               (owner 2026-10-22)
             one name match, no email on the row → link; with another email
               → `possible_match` (Link / Create as new / Skip)
  A5       zero usable Program Roles rows (from the snapshot, R2: "Don't
           sync" Designations excluded; rows on programs missing from the
           Public table count) and no sync-given default pair →
           `no_program_roles` (Assign default (User, Hub) / Skip). Not
           raised when the linked or matched Hub user already holds ANY
           assignment (`_asks_about_roles`, middleware plan MW46), except
           for a not yet linked person whose newest answer was Skip.
  HR       for the row the person is (linked, matched or being created),
           the three-way merge of every HR field (hr_fields.py): conflicts →
           `field_conflict` (one per field); a signed-in person's Work Email
           change → `work_email_change_signed_in` (E1); a new email another
           row holds → `email_taken` with `field` set (the match-time one
           has `field = ""`).
  hold     any of these items holds the whole person (v2 §3.5): no create,
           no link, no HR field, no default. A remembered answer is APPLIED
           instead (Link, Create new, Assign default, Accept Airtable, Keep
           current, Apply + …), except Skip, which holds.
  apply    link (store the Record ID) or create the `users` row (every HR
           field, the Record ID, has_signed_in false; `add_default_assignment`
           is NOT called); the HR fields' updates; the sync-given default
           pair when answered. A headshot is uploaded to R2 before the
           person's commit and the old object deleted only after it (A-5,
           v2 §7's guards); without R2 settings the field is skipped, with
           one warning per run.

Afterwards, every non-deleted row with a Record ID that is not in this run
→ `user_deleted` (Remove synced access / Keep / Delete user).

Then, 2-way only (`hub_added`; middleware plan §5.9, 2-way plan §5.18): a
live person with a Work Email and no Record ID, for whom this run read no
Airtable row with one of their addresses and whom no match item names, was
made in the Hub. "Sync to Airtable" (`users.send_to_airtable`) decides:
  on            the run creates their Users row itself (`send_additions`,
                MW55), whenever they were made, unless something stands in
                the way (`hub_added`): then they are asked about
  not decided   asked about: `user_hub_added` on the key `hub:<user id>`
                (Accept Hub creates the Users row / Keep in Hub only sets the
                setting to off). It holds nothing
  off           never sent, never asked (counted `hub_people_not_sent`)
A marker
on the person's `user_hub` record (sent_markers.py: a simulated create, or
one whose answer never arrived) is counted instead of asked about, and
settled as a scope's is.

The sync record (`entity = 'user'`) keeps `latest_airtable` (resolutions
apply from it, C4), `hub_id`, and as `base` the agreed value of every HR
field (hr_fields' canonical form). A missing key = not agreed yet = a first
link (M2: a conflict if they differ). `managed_assignment_id` is set only for
a sync-given default pair (A5). Two more keys live in `base`: `default`
(the sync gave the default pair once) and, for a person the sync created,
`default_check` ("pending" until the end-of-run check of default_check.py,
then "done"; MW7).

Preview computes everything and writes only log rows; would-be users live
in the step's in-memory index and are handed to the Program Roles step in
`ctx.state[VIRTUAL_USERS]`, with `ctx.state[HELD_PEOPLE]` (and its M7
subset, `ctx.state[DELETED_PEOPLE]`) in every run.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db_v2.models.airtable_sync import AirtableSyncRecordV2
from app.db_v2.models.role import RoleV2
from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.scope import ScopeV2
from app.db_v2.models.user import UserV2
from app.services.airtable_sync import r2 as r2_store
from app.services.airtable_sync import sent_markers
from app.services.airtable_sync.hr_fields import (
    BY_NAME,
    Change,
    Plan,
    column_value,
    plan_fields,
)
from app.services.airtable_sync.items import ItemBook
from app.services.rbac_assignment_service import public_pair_ids
from app.services.rbac_graph_service import RbacGraphError

if TYPE_CHECKING:
    from app.services.airtable_sync.additions import Addition
    from app.services.airtable_sync.airtable_reader import SnapshotRecord
    from app.services.airtable_sync.runner import RunContext

ENTITY = "user"
SYNC_SOURCE = "airtable_sync"

# Person-level kinds (v2 §3.5): each holds the whole person.
PERSON_KINDS = (
    "no_work_email",
    "duplicate_work_email",
    "possible_match",
    "ambiguous_match",
    "email_taken",
    "no_program_roles",
    "field_conflict",
    "work_email_change_signed_in",
)
FIELD_CONFLICT = "field_conflict"
EMAIL_CHANGE = "work_email_change_signed_in"
EMAIL_TAKEN = "email_taken"
# E1's choices that apply the new address.
APPLY_EMAIL = ("apply_keep_alias", "apply_drop_old")
# A remembered answer, by (kind, field).
Answers = dict[tuple[str, str], tuple[str, Any]]
USER_DELETED = "user_deleted"
# A person made in the Hub (2-way only, §5.9): on `hub:<user id>`.
USER_HUB_ADDED = "user_hub_added"
USER_HUB = "user_hub"  # the `hub:` records' entity for people
NO_PROGRAM_ROLES = "no_program_roles"
TWO_WAY = "two_way"
ACCEPT_HUB = "accept_hub"
KEEP_HUB = "keep_hub"
USERS_TABLE = "users"  # the sink's entity, and the write switch's name
IDENTITY_FIELDS = ("name", "work_email", "alias_email")
# The four values a Hub-made person's Users row is created with.
PERSON_VALUES = ("first_name", "last_name", "work_email", "alias_email")

# ctx.state keys, for the Program Roles step (phase 5).
HELD_PEOPLE = "users_held"  # Users Record IDs held (or skipped, M7) this run
DELETED_PEOPLE = "users_deleted_in_hub"  # the M7 subset of HELD_PEOPLE
VIRTUAL_USERS = "virtual_users"  # preview: Record ID → the would-be HubUser
# Preview: Record IDs this step would give the default pair (a remembered
# "Assign default"), so the end-of-run check never logs a second one.
DEFAULTED_PEOPLE = "users_defaulted"

# MW7 (default_check.py): a person the sync creates is marked in their sync
# record's `base`; the end-of-run check turns the mark to "done".
DEFAULT_CHECK = "default_check"
DEFAULT_CHECK_PENDING = "pending"
DEFAULT_CHECK_DONE = "done"

LogFn = Callable[..., Any]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def name_key(name: str | None) -> str:
    return (name or "").strip().casefold()


def _email(value: str | None) -> str | None:
    return (value or "").strip().lower() or None


def airtable_identity(fields: dict) -> dict:
    return {f: fields.get(f) for f in IDENTITY_FIELDS}


def hub_key(user_id: int) -> str:
    """The `hub:<user id>` key of a Hub-made person's `user_hub` record and
    of their `user_hub_added` item (two_way.hub_record_id)."""
    return f"hub:{int(user_id)}"


# ---------------------------------------------------------
# The Hub's users, as the step sees them
# ---------------------------------------------------------


@dataclass
class HubUser:
    id: int | None  # None: a user a preview would create
    name: str
    work_email: str | None
    alias_email: str | None
    record_id: str | None
    is_deleted: bool = False
    virtual: bool = False

    @property
    def emails(self) -> list[str]:
        return [e for e in (self.work_email, self.alias_email) if e]

    def describe(self) -> dict:
        return {
            "user_id": self.id,
            "name": self.name,
            "work_email": self.work_email,
            "alias_email": self.alias_email,
            "airtable_record_id": self.record_id,
        }


class UserIndex:
    """Every `users` row (soft-deleted ones too: M7 needs to see them),
    indexed by Record ID, email (both columns) and name. Kept current as the
    step links and creates."""

    def __init__(self, users: Iterable[HubUser]) -> None:
        self.users: list[HubUser] = []
        self.by_id: dict[int, HubUser] = {}
        self.by_record_id: dict[str, HubUser] = {}
        self._by_email: dict[str, list[HubUser]] = {}
        self._by_name: dict[str, list[HubUser]] = {}
        for hu in users:
            self.add(hu)

    @classmethod
    def load(cls, db: Session) -> UserIndex:
        rows = db.query(
            UserV2.id, UserV2.name, UserV2.work_email, UserV2.alias_email, UserV2.airtable_record_id, UserV2.is_deleted
        ).all()
        return cls(
            HubUser(id=r[0], name=r[1] or "", work_email=_email(r[2]), alias_email=_email(r[3]), record_id=r[4], is_deleted=bool(r[5]))
            for r in rows
        )

    def add(self, hu: HubUser) -> None:
        self.users.append(hu)
        if hu.id is not None:
            self.by_id[hu.id] = hu
        if hu.record_id:
            self.by_record_id[hu.record_id] = hu
        for e in hu.emails:
            self._by_email.setdefault(e, []).append(hu)
        self._by_name.setdefault(name_key(hu.name), []).append(hu)

    def update(self, hu: HubUser, **changes: Any) -> None:
        """The step changed this row's name or emails: re-index it, so later
        records match and check emails against what the Hub now holds."""
        for e in hu.emails:
            self._by_email[e] = [x for x in self._by_email.get(e, ()) if x is not hu]
        names = self._by_name.get(name_key(hu.name), [])
        self._by_name[name_key(hu.name)] = [x for x in names if x is not hu]
        for attr, value in changes.items():
            setattr(hu, attr, value)
        for e in hu.emails:
            self._by_email.setdefault(e, []).append(hu)
        self._by_name.setdefault(name_key(hu.name), []).append(hu)

    def link(self, hu: HubUser, rid: str, *, virtual: bool = False) -> None:
        hu.record_id = rid
        self.by_record_id[rid] = hu
        hu.virtual = hu.virtual or virtual

    def email_hits(self, work: str | None, alias: str | None) -> list[tuple[HubUser, str]]:
        """Distinct rows holding either Airtable email in either column,
        with the Airtable field that hit, Work Email first (K2 steps 2–3)."""
        out: list[tuple[HubUser, str]] = []
        for via, e in (("work_email", work), ("alias_email", alias)):
            for hu in self._by_email.get(e, ()) if e else ():
                if all(hu is not seen for seen, _ in out):
                    out.append((hu, via))
        return out

    def unlinked_named(self, name: str) -> list[HubUser]:
        """K2 step 4's candidates: same name, no Record ID, not deleted."""
        return [hu for hu in self._by_name.get(name_key(name), ()) if hu.record_id is None and not hu.is_deleted]


# ---------------------------------------------------------
# K2 matching (pure)
# ---------------------------------------------------------


@dataclass
class Match:
    # linked   the row already holds this Record ID
    # match    a row to link (email / name)
    # create   no row: a new one
    # deleted  M7: skip quietly
    # item     a person-level item stands in the way
    outcome: str
    user: HubUser | None = None
    via: str | None = None
    kind: str | None = None
    payload: dict = field(default_factory=dict)


def match_person(index: UserIndex, rid: str, fields: dict) -> Match:
    name, work, alias = fields.get("name"), fields.get("work_email"), fields.get("alias_email")
    airtable = airtable_identity(fields)
    hu = index.by_record_id.get(rid)
    if hu is not None:
        return Match("deleted" if hu.is_deleted else "linked", hu, "record_id")

    hits = index.email_hits(work, alias)
    if hits:
        for hu, via in hits:
            if hu.is_deleted:
                return Match("deleted", hu, via)
        if len(hits) > 1:
            return Match(
                "item",
                kind="ambiguous_match",
                payload={
                    "reason": "email",
                    "airtable": airtable,
                    "candidates": [{**hu.describe(), "matched_by": via} for hu, via in hits],
                    # Create new would collide with the candidates' emails.
                    "choices": ["link", "skip"],
                },
            )
        hu, via = hits[0]
        if hu.record_id:  # linked to ANOTHER Airtable record (ours missed above)
            return Match(
                "item",
                user=hu,
                kind="email_taken",
                payload={"airtable": airtable, "email": work if via == "work_email" else alias, "matched_by": via, "taken_by": hu.describe()},
            )
        return Match("match", hu, via)

    candidates = index.unlinked_named(name)
    if len(candidates) > 1:
        return Match(
            "item",
            kind="ambiguous_match",
            payload={
                "reason": "name",
                "airtable": airtable,
                "candidates": [{**c.describe(), "matched_by": "name"} for c in candidates],
                "choices": ["link", "create_new", "skip"],
            },
        )
    if candidates:
        c = candidates[0]
        if not c.emails:
            return Match("match", c, "name")
        return Match(
            "item",
            user=c,
            kind="possible_match",
            payload={"airtable": airtable, "candidate": c.describe(), "choices": ["link", "create_new", "skip"]},
        )
    return Match("create")


def answered_match(index: UserIndex, rid: str, kind: str, resolution: str, data: Any, payload: dict) -> Match | None:
    """What a Link / Create new answer to a match item means now; None when
    it no longer can be applied (the row went away, was deleted or linked to
    someone else) — then the person waits."""
    if resolution == "create_new":
        return Match("create")
    if resolution != "link":
        return None
    target_id = (data or {}).get("user_id")
    if target_id is None and kind == "possible_match":
        target_id = (payload.get("candidate") or {}).get("user_id")
    hu = index.by_id.get(target_id) if target_id is not None else None
    if hu is None or hu.is_deleted or (hu.record_id not in (None, rid)):
        return None
    return Match("linked" if hu.record_id == rid else "match", hu, "resolution")


# ---------------------------------------------------------
# Writes, shared by the step and by resolutions
# ---------------------------------------------------------


class UserWriter:
    """The writes a person's pipeline makes — link, create, the HR fields,
    headshots, the default pair, the sync record — for the step (`ctx.log`)
    and for resolutions (a log with `resolution_item_id`). In a preview only
    the index changes and log rows are written, and R2 is never called.

    Old headshot objects wait in `pending_deletes` until the caller has
    committed the person, then `delete_old_headshots` (A-5: upload → commit
    → delete); a rollback forgets them (`reload`)."""

    _KEEP = object()

    def __init__(
        self, db: Session, log: LogFn, *, dry_run: bool, run_id: int | None, r2: r2_store.R2Config | None = None
    ) -> None:
        self.db = db
        self._log = log
        self.dry_run = dry_run
        self.run_id = run_id
        self.r2 = r2
        self._store: r2_store.HeadshotStore | None = None
        # (record id, user id, subject, old URL) to delete after the commit
        self.pending_deletes: list[tuple[str, int, str | None, str]] = []
        self.created_bases: dict[str, dict] = {}  # `create` → `apply`
        self.index = UserIndex.load(db)
        self.counts: Counter[str] = Counter()
        self.load_records()

    def load_records(self) -> None:
        self.records: dict[str, AirtableSyncRecordV2] = {
            r.airtable_record_id: r for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == ENTITY)
        }

    def reload(self) -> None:
        """After a rollback: the index and records are re-read from the DB,
        and the rolled-back person's old headshot is NOT deleted."""
        self.index = UserIndex.load(self.db)
        self.load_records()
        self.pending_deletes.clear()
        self.created_bases.clear()

    def log(self, action: str, **kw: Any) -> None:
        self._log(ENTITY, action, **kw)

    # ── sync records ────────────────────────────────────────────────────

    def base_of(self, rid: str, hu: HubUser | None) -> dict:
        record = self.records.get(rid)
        if record is None or hu is None or hu.id is None or record.hub_id != hu.id or not record.base:
            return {}
        return dict(record.base)

    # ── the HR merge (hr_fields.py) ─────────────────────────────────────

    def _email_owner(self, hu: HubUser | None) -> Callable[[str], dict | None]:
        """Another row (any, soft-deleted too) holding this address in
        either column, as the step's index sees it now."""

        def owner(email: str) -> dict | None:
            for other, _via in self.index.email_hits(email, None):
                if other is not hu:
                    return other.describe()
            return None

        return owner

    def plan_for(self, rid: str, m: Match, fields: dict) -> Plan | None:
        """The merge for the row the person is (linked / matched) or will be
        (created); None while no row is decided (a match item)."""
        if m.outcome == "create":
            return plan_fields(None, {}, fields, signed_in=False, r2=self.r2, email_owner=self._email_owner(None))
        if m.outcome not in ("linked", "match") or m.user is None or m.user.id is None:
            return None
        row = self.db.get(UserV2, m.user.id)
        if row is None:
            return None
        plan = plan_fields(
            row,
            self.base_of(rid, m.user),
            fields,
            signed_in=bool(row.has_signed_in),  # read fresh, per person (E1)
            r2=self.r2,
            email_owner=self._email_owner(m.user),
        )
        return plan

    def _store_or_fail(self) -> r2_store.HeadshotStore:
        if self._store is None:
            try:
                self._store = r2_store.make_store(self.r2)
            except Exception as exc:
                raise r2_store.HeadshotError(f"R2 client unavailable ({type(exc).__name__})") from None
        return self._store

    def write_field(self, row: UserV2 | None, hu: HubUser, c: Change, fields: dict, log: dict, *, quiet: bool = False) -> bool:
        """Write Airtable's value of one field (not in a preview). False when
        it could not be written (a failed headshot upload): the field, and
        its base, stay as they were."""
        f = BY_NAME[c.field]
        if f.kind == "headshot":
            return self._write_headshot(row, hu, c, fields, log, quiet=quiet)
        if row is not None and not self.dry_run:
            setattr(row, f.name, column_value(f, fields))
        if not quiet:
            self.counts["fields_updated"] += 1
            self.log("field_updated", **log, field=f.name, old_value=c.hub, new_value=c.airtable)
        return True

    def _write_headshot(self, row: UserV2 | None, hu: HubUser, c: Change, fields: dict, log: dict, *, quiet: bool) -> bool:
        attachment = (fields.get("headshot") or [None])[0] if c.airtable else None
        new_url = None
        if attachment is not None:
            key = self.r2.key_for(attachment["id"], attachment.get("filename"))
            new_url = self.r2.url_for(key)
            if not self.dry_run:  # a preview never calls R2
                try:
                    store = self._store_or_fail()
                    body, fetched = r2_store.FETCH(attachment.get("url") or "")
                    store.put(key, body, r2_store.content_type_for(attachment.get("filename"), fetched))
                except r2_store.HeadshotError as exc:
                    self.counts["headshot_upload_failed"] += 1
                    self.log("headshot_upload_failed", **log, field="headshot", old_value=attachment["id"], new_value=str(exc))
                    return False
                self.counts["headshots_uploaded"] += 1
        old_url = row.headshot if row is not None else None
        if row is not None and not self.dry_run:
            row.headshot = new_url
            if old_url and old_url != new_url and hu.id is not None:
                self.pending_deletes.append((log.get("airtable_record_id"), hu.id, log.get("subject"), old_url))
        if not quiet:
            self.counts["fields_updated"] += 1
            self.log("field_updated", **log, field="headshot", old_value=old_url, new_value=new_url)
        return True

    def delete_old_headshots(self) -> None:
        """After the person's commit: delete each replaced or cleared
        headshot's old object, if every guard of v2 §7 holds (only what the
        sync just switched away from; only inside R2_PUBLIC_BASE_URL +
        R2_KEY_PREFIX; only if no `users` row still holds the URL). A failed
        delete only logs. The caller commits the log rows."""
        pending, self.pending_deletes = self.pending_deletes, []
        for rid, user_id, subject, url in pending:
            log = {"airtable_record_id": rid, "hub_id": user_id, "subject": subject, "field": "headshot"}
            key = self.r2.key_of(url) if self.r2 is not None else None
            if key is None:
                self.log("headshot_delete_skipped", **log, old_value=url, new_value="outside_r2_area")
                continue
            if self.db.query(UserV2.id).filter(UserV2.headshot == url).first() is not None:
                self.log("headshot_delete_skipped", **log, old_value=url, new_value="still_used")
                continue
            try:
                self._store_or_fail().delete(key)
            except r2_store.HeadshotError as exc:
                self.counts["headshot_delete_failed"] += 1
                self.log("headshot_delete_failed", **log, old_value=key, new_value=str(exc))
                continue
            self.counts["headshots_deleted"] += 1
            self.log("headshot_object_deleted", **log, old_value=key)

    def merge(self, rid: str, hu: HubUser, fields: dict, plan: Plan | None, answers: Answers) -> tuple[dict, bool]:
        """Apply the plan to a linked / matched person, with the answers that
        cleared its items. Returns (the new base, whether anything was
        written). The caller has made sure every item is answered."""
        if plan is None:
            return self.base_of(rid, hu), False
        base = dict(plan.base)
        row = self.db.get(UserV2, hu.id) if hu.id is not None else None
        log = {"airtable_record_id": rid, "hub_id": hu.id, "subject": fields.get("name")}
        # (The Hub never writes an HR field to Airtable, so nothing was ever
        # "sent" for one: a `hub_sent` entry under a field's name is old data
        # of the withdrawn HR Accept Hub and is not read.)
        for c in plan.hub_differs:
            self.counts["hub_differs"] += 1
            self.log("hub_differs", **log, field=c.field, old_value=c.base, new_value=c.hub)
        for c in plan.invalid:
            self.counts["fields_invalid"] += 1
            self.log("field_invalid", **log, field=c.field, old_value=c.hub, new_value=c.airtable)
        writes = list(plan.updates)
        for c in plan.conflicts:
            choice = answers.get((FIELD_CONFLICT, c.field), ("",))[0]
            if choice == "accept_airtable":
                writes.append(c)
            elif choice in ("keep_current", "accept_hub"):
                # M3: the base moves, the Hub stays. Accept Hub's Hub side is
                # exactly this (2-way Rule 1: the base takes Airtable's OLD
                # value); a remembered one never calls Airtable (§5.4).
                base[c.field] = c.airtable
                self.counts["hub_differs"] += 1
                self.log("hub_differs", **log, field=c.field, old_value=c.airtable, new_value=c.hub)
        email_choice = answers.get((EMAIL_CHANGE, ""), ("",))[0]
        if plan.email_change is not None and email_choice == "accept_hub":
            # E1 answered with Accept Hub: the Hub keeps its (sign-in)
            # address, the base takes Airtable's old one (Rule 1), and the
            # person is no longer held (§5.5).
            c = plan.email_change
            base[c.field] = c.airtable
            self.counts["hub_differs"] += 1
            self.log("hub_differs", **log, field=c.field, old_value=c.airtable, new_value=c.hub)
        if plan.email_change is not None and email_choice in APPLY_EMAIL:
            writes.append(plan.email_change)
        identity = {"name": hu.name, "work_email": hu.work_email, "alias_email": hu.alias_email}
        written = False
        for c in writes:
            if self.write_field(row, hu, c, fields, log):
                base[c.field] = c.airtable
                written = True
                if c.field in identity:
                    identity[c.field] = c.airtable
        if plan.email_change is not None and email_choice in APPLY_EMAIL:
            old = plan.email_change.hub
            if email_choice == "apply_keep_alias" and plan.alias_offer:
                if row is not None and not self.dry_run:
                    row.alias_email = old
                self.counts["fields_updated"] += 1
                self.log("field_updated", **log, field="alias_email", old_value=None, new_value=old)
                # The base keeps Airtable's (empty) alias: from now on the
                # Hub's alias shows as "Hub differs" and is kept (v1 §5.3.7).
                base["alias_email"] = None
                identity["alias_email"] = old
            self.log(
                "email_change_not_rekeyed",
                **log,
                field="work_email",
                old_value=old,
                new_value="Threads, notifications and edit-lock holders still name the old address.",
            )
        if identity != {"name": hu.name, "work_email": hu.work_email, "alias_email": hu.alias_email}:
            self.index.update(hu, **identity)
        if written and row is not None and not self.dry_run:
            row.updated_at = _utc_now()
            self.db.flush()  # a unique email index refuses here, inside the caller's try
        return base, written

    def save_record(self, rid: str, fields: dict, *, hub_id: int | None, base: Any = _KEEP, managed: Any = _KEEP) -> None:
        if self.dry_run:
            return
        record = self.records.get(rid)
        if record is None:
            record = AirtableSyncRecordV2(entity=ENTITY, airtable_record_id=rid)
            self.db.add(record)
            self.records[rid] = record
        record.hub_id = hub_id
        record.latest_airtable = dict(fields)
        if self.run_id is not None:
            record.last_seen_run_id = self.run_id
        if base is not self._KEEP:
            record.base = base
        if managed is not self._KEEP:
            record.managed_assignment_id = managed

    # ── link / create ───────────────────────────────────────────────────

    def link(self, hu: HubUser, rid: str, *, via: str, subject: str | None) -> None:
        if not self.dry_run:
            row = self.db.get(UserV2, hu.id)
            row.airtable_record_id = rid
            row.updated_at = _utc_now()
            self.db.flush()
        self.index.link(hu, rid, virtual=self.dry_run)
        self.counts["linked"] += 1
        self.log("linked", airtable_record_id=rid, hub_id=hu.id, subject=subject, field=via, old_value=hu.name, new_value=rid)

    def create(self, rid: str, fields: dict) -> HubUser:
        """A new `users` row with every HR field the run read (v1 §5.3.4),
        the headshot uploaded. Its base (every field written) is left in
        `created_bases[rid]` for `apply`."""
        name, work, alias = fields.get("name"), fields.get("work_email"), fields.get("alias_email")
        plan = plan_fields(None, {}, fields, signed_in=False, r2=self.r2, email_owner=self._email_owner(None))
        base: dict = {}
        row = None
        if self.dry_run:
            hu = HubUser(id=None, name=name, work_email=work, alias_email=alias, record_id=rid, virtual=True)
        else:
            now = _utc_now()
            columns = {c.field: column_value(BY_NAME[c.field], fields) for c in plan.updates if BY_NAME[c.field].kind != "headshot"}
            row = UserV2(
                **{**columns, "name": name, "work_email": work, "alias_email": alias},
                airtable_record_id=rid,
                has_signed_in=False,
                created_at=now,
                updated_at=now,
            )
            self.db.add(row)
            self.db.flush()
            hu = HubUser(id=row.id, name=name, work_email=work, alias_email=alias, record_id=rid)
        log = {"airtable_record_id": rid, "hub_id": hu.id, "subject": name}
        for c in plan.updates:
            if BY_NAME[c.field].kind != "headshot" or self.write_field(row, hu, c, fields, log, quiet=True):
                base[c.field] = c.airtable
            else:
                # The upload failed: agree on the Hub's (empty) headshot, so
                # the next run retries it as an update, not a first-link
                # conflict.
                base[c.field] = None
        for c in plan.invalid:
            self.counts["fields_invalid"] += 1
            self.log("field_invalid", **log, field=c.field, new_value=c.airtable)
        self.index.add(hu)
        self.counts["created"] += 1
        self.log("user_created", **log, new_value={c.field: c.airtable for c in plan.updates} or airtable_identity(fields))
        self.created_bases[rid] = base
        return hu

    # ── the sync-given default pair (A5, D3) ────────────────────────────

    def sync_default(self, rid: str, hu: HubUser | None) -> RoleAssignmentV2 | None:
        """The person's sync-given (User, Hub) row, if it still exists."""
        record = self.records.get(rid)
        if hu is None or hu.id is None or record is None or record.hub_id != hu.id or record.managed_assignment_id is None:
            return None
        row = self.db.get(RoleAssignmentV2, record.managed_assignment_id)
        return row if row is not None and row.user_id == hu.id else None

    def default_removed_by_hub(self, rid: str, hu: HubUser | None) -> bool:
        """The sync gave the default pair once (`base.default`) and an admin
        has since removed it: the Hub's choice stands (M1), so it is neither
        given again nor asked about."""
        return bool(self.base_of(rid, hu).get("default")) and self.sync_default(rid, hu) is None

    def ensure_default(self, rid: str, hu: HubUser) -> int | None:
        """Give the sync-given default pair (never stacked: nothing is
        written when the person already holds (User, Hub), whatever its
        source). Returns the managed assignment id to record, or None."""
        existing = self.sync_default(rid, hu)
        if existing is not None:
            return existing.id
        if self.default_removed_by_hub(rid, hu):
            return None
        pair = public_pair_ids(self.db)
        if pair is None:
            self.log("default_unavailable", airtable_record_id=rid, hub_id=hu.id, subject=hu.name)
            return None
        role_id, scope_id = pair
        if hu.id is not None:
            held = (
                self.db.query(RoleAssignmentV2.id)
                .filter_by(user_id=hu.id, role_id=role_id, scope_id=scope_id)
                .first()
            )
            if held is not None:
                self.log("default_already_held", airtable_record_id=rid, hub_id=hu.id, subject=hu.name, new_value=held[0])
                return None
        assignment_id = None
        if not self.dry_run:
            row = RoleAssignmentV2(
                user_id=hu.id, role_id=role_id, scope_id=scope_id, source=SYNC_SOURCE, created_at=_utc_now()
            )
            self.db.add(row)
            self.db.flush()
            assignment_id = row.id
        self.counts["defaults_assigned"] += 1
        self.log(
            "assignment_created",
            airtable_record_id=rid,
            hub_id=hu.id,
            subject=hu.name,
            field="default",
            new_value={"assignment_id": assignment_id, "role_id": role_id, "scope_id": scope_id},
        )
        return assignment_id

    # ── applying one person ─────────────────────────────────────────────

    def apply(
        self,
        rid: str,
        fields: dict,
        m: Match,
        *,
        want_default: bool,
        plan: Plan | None = None,
        answers: Answers | None = None,
    ) -> HubUser:
        """Link or create, then the HR fields (with the answers that cleared
        the person's items), then the default pair if answered, then the
        record. The caller commits (or rolls back on a refusal), then calls
        `delete_old_headshots`."""
        name = fields.get("name")
        if plan is None:
            plan = self.plan_for(rid, m, fields)
        if m.outcome == "create":
            hu = self.create(rid, fields)
            base = self.created_bases.pop(rid, None) or airtable_identity(fields)
        else:
            hu = m.user
            if m.outcome == "match":
                self.link(hu, rid, via=m.via, subject=name)
            base, written = self.merge(rid, hu, fields, plan, answers or {})
            if m.outcome == "linked" and not written:
                self.counts["unchanged"] += 1
        if m.outcome == "create":
            # MW7: checked at the end of the run (default_check.py), once
            # the person's Program Roles have been applied. Here, not in
            # `create`: an empty created base falls back to the identity.
            base[DEFAULT_CHECK] = DEFAULT_CHECK_PENDING
        managed: Any = self._KEEP
        if want_default:
            managed = self.ensure_default(rid, hu)
            if managed is not None:
                base["default"] = True  # the sync gave it (D3: never silently removed)
        self.save_record(rid, fields, hub_id=hu.id, base=base, managed=managed)
        return hu


# ---------------------------------------------------------
# The step
# ---------------------------------------------------------


@dataclass(frozen=True)
class ItemSpec:
    kind: str
    field: str
    inputs: Any  # the fingerprint's inputs: Airtable's side only
    payload: dict
    hub_id: int | None


def field_item_specs(plan: Plan, hu: HubUser | None) -> list[ItemSpec]:
    """The HR merge's items, for the step and for a resolution that finds
    them first (a Link answer): one `field_conflict` per field (M1/M2), E1,
    and `email_taken` per email field (`field` set)."""
    who = hu.describe() if hu is not None else None
    hub_id = hu.id if hu is not None else None
    specs = [
        ItemSpec(
            FIELD_CONFLICT,
            c.field,
            {"airtable": c.airtable},
            {**c.describe(), "hub_user": who, "choices": ["accept_airtable", "keep_current"]},
            hub_id,
        )
        for c in plan.conflicts
    ]
    if plan.email_change is not None:
        c = plan.email_change
        choices = (["apply_keep_alias"] if plan.alias_offer else []) + ["apply_drop_old", "skip"]
        specs.append(ItemSpec(EMAIL_CHANGE, "", {"work_email": c.airtable}, {**c.describe(), "hub_user": who, "choices": choices}, hub_id))
    specs += [
        ItemSpec(EMAIL_TAKEN, c.field, {"email": c.airtable}, {**c.describe(), "email": c.airtable, "taken_by": other, "hub_user": who}, hub_id)
        for c, other in plan.taken
    ]
    return specs


def synced_assignments(db: Session, user_id: int) -> list[dict]:
    rows = (
        db.query(RoleAssignmentV2.id, RoleV2.name, ScopeV2.name)
        .join(RoleV2, RoleV2.id == RoleAssignmentV2.role_id)
        .join(ScopeV2, ScopeV2.id == RoleAssignmentV2.scope_id)
        .filter(RoleAssignmentV2.user_id == user_id, RoleAssignmentV2.source == SYNC_SOURCE)
        .order_by(RoleAssignmentV2.id)
        .all()
    )
    return [{"assignment_id": i, "role": r, "scope": s} for i, r, s in rows]


class _UsersStep:
    def __init__(self, ctx: RunContext) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.book = ItemBook(ctx, ENTITY)
        self.writer = UserWriter(ctx.db, ctx.log, dry_run=ctx.dry_run, run_id=ctx.run_id, r2=ctx.config.r2)
        self.counts = self.writer.counts
        self.held: set[str] = set()
        self.deleted_in_hub: set[str] = set()
        self.defaulted: set[str] = set()  # preview only (DEFAULTED_PEOPLE)
        self.warned_no_r2 = False
        # For `hub_added`: every address this run read in Airtable's Users,
        # and the Hub users a match item names (its candidates).
        self.airtable_emails: set[str] = set()
        self.named_in_items: set[int] = set()
        # What this run may send by itself (None in 1-way), and the people
        # found so far, sent once the step's work is committed.
        self.additions = getattr(ctx, "additions", None)
        self.to_send: list[Addition] = []
        self._program_roles()

    # ── A5 inputs, from the snapshot (R2) ───────────────────────────────

    def _program_roles(self) -> None:
        """The "Don't sync" rows per person, resolved like the Program Roles
        step does (plan_airtable_middleware §4.2 step 2: through the option
        id when the options were read, else by name)."""
        # Local: program_roles_step imports this module.
        from app.services.airtable_sync.designations import INDEX_STATE, DesignationIndex

        index = self.ctx.state.get(INDEX_STATE) or DesignationIndex.from_db(self.db)
        self.usable: Counter[str] = Counter()
        # [program, designation, option id or None] per "Don't sync" row.
        self.dont_sync_rows: dict[str, list[list[str | None]]] = {}
        for rec in self.ctx.snapshot.program_roles:
            emp = rec.fields.get("employee_record_id")
            if not emp:
                continue
            designation = rec.fields.get("designation")
            res = index.resolve(designation or "")
            if res.action == "dont_sync":
                self.dont_sync_rows.setdefault(emp, []).append([rec.fields.get("program_record_id"), designation, res.option_id])
            else:
                self.usable[emp] += 1

    def _no_program_roles_inputs(self, rid: str) -> tuple[list, dict, dict | None]:
        """(the payload's rows, inputs, legacy inputs) of `no_program_roles`:
        the option ids when every "Don't sync" row resolved to one, with the
        name-based rows as ItemBook's alias; today's rows otherwise."""
        rows = sorted(self.dont_sync_rows.get(rid, []), key=lambda r: [x or "" for x in r])
        by_name = [[program, designation] for program, designation, _ in rows]
        if rows and all(option_id is not None for _, _, option_id in rows):
            by_id = sorted([[program, option_id] for program, _, option_id in rows], key=lambda r: [x or "" for x in r])
            return by_name, {"dont_sync_rows": by_id}, {"dont_sync_rows": by_name}
        return by_name, {"dont_sync_rows": by_name}, None

    def _asks_about_roles(self, rid: str, matched: HubUser | None, linked: HubUser | None) -> bool:
        """Whether a person with no usable Program Roles row is asked about
        (`no_program_roles`); middleware plan MW46, owner 2026-12-19, 1-way
        and 2-way. NOT when the Hub user they are (linked) or would be (a
        clean match) already holds ANY assignment, whoever gave it: the item
        is for a person who would have no access.

        One exception, for a person NOT linked yet whose newest answer to
        the item was Skip: an admin chose to leave them out, so they are
        asked as before (the same rows stay held by the remembered Skip,
        changed "Don't sync" rows ask again). A LINKED person's old Skip no
        longer holds them once they hold something."""
        if matched is None or matched.id is None:
            return True
        if self.db.query(RoleAssignmentV2.id).filter(RoleAssignmentV2.user_id == matched.id).first() is None:
            return True
        return linked is None and self.book.latest_answer(rid, NO_PROGRAM_ROLES) == "skip"

    def commit(self) -> None:
        self.ctx.commit()
        self.book.committed()
        if self.writer.pending_deletes:  # only now: the Hub has switched (A-5)
            self.writer.delete_old_headshots()
            self.ctx.commit()

    def reload(self) -> None:
        """Roll back to the last commit and read the Hub's side again."""
        self.db.rollback()
        self.book.rolled_back()
        self.writer.reload()

    def refused(self, exc: Exception, rid: str, name: str | None) -> None:
        """A write the DB or a service refused (an email taken by a
        concurrent sign-in, …): undo this person only, log, carry on (R3)."""
        self.reload()
        self.counts["errors"] += 1
        code = getattr(exc, "code", type(exc).__name__)
        message = getattr(exc, "message", None) or str(getattr(exc, "orig", exc))
        self.writer.log("user_error", airtable_record_id=rid, subject=name, old_value=code, new_value=message[:500])
        self.held.add(rid)
        self.commit()

    # ── one person ──────────────────────────────────────────────────────

    def sync_person(self, rec: SnapshotRecord, rid: str, duplicates: dict[str, list[str]]) -> None:
        book, writer, fields = self.book, self.writer, rec.fields
        name, work = fields.get("name"), fields.get("work_email")
        airtable = airtable_identity(fields)
        # Every person-level kind is re-checked below, and a person in
        # Airtable is not deleted from it.
        book.evaluate(rid, PERSON_KINDS + (USER_DELETED,))
        m = match_person(writer.index, rid, fields)

        if m.outcome == "deleted":  # M7: never matched, updated or reported
            self.counts["skipped_deleted_in_hub"] += 1
            self.held.add(rid)
            self.deleted_in_hub.add(rid)
            writer.log("skipped_deleted_in_hub", airtable_record_id=rid, hub_id=m.user.id, subject=name, field=m.via)
            self.commit()
            return

        hu_linked = m.user if m.outcome == "linked" else None
        linked_id = hu_linked.id if hu_linked else None
        # The row the person would be (linked or a clean email/name match),
        # shown on the items that hold them.
        matched = m.user if m.outcome in ("linked", "match") else None
        matched_id = matched.id if matched else None
        hold: list[str] = []
        answers: Answers = {}

        def raise_(kind: str, *, inputs: Any, payload: dict, hub_id: int | None = None, field: str = "", legacy: Any = None) -> None:
            outcome = book.raise_item(
                rid, kind, inputs=inputs, payload=payload, subject=name, hub_id=hub_id, field=field,
                legacy_inputs=legacy,
            )
            answer = book.answer(rid, kind, field) if outcome == "remembered" else None
            if answer is None or answer[0] == "skip":
                hold.append(kind)
            else:
                answers[(kind, field)] = answer

        if not work:
            raise_("no_work_email", inputs="blank", payload={"airtable": airtable}, hub_id=matched_id)
        elif len(duplicates.get(work, ())) > 1:
            others = sorted(r for r in duplicates[work] if r != rid)
            raise_(
                "duplicate_work_email",
                inputs={"work_email": work, "records": sorted(duplicates[work])},
                payload={"airtable": airtable, "work_email": work, "other_records": others},
                hub_id=matched_id,
            )
        if m.outcome == "item":
            raise_(m.kind, inputs=airtable, payload=m.payload)
            named = [m.user.describe()] if m.user is not None else []
            named += [m.payload.get("candidate") or {}, m.payload.get("taken_by") or {}, *m.payload.get("candidates", [])]
            self.named_in_items.update(c["user_id"] for c in named if isinstance(c.get("user_id"), int))
        if writer.default_removed_by_hub(rid, hu_linked):
            # The sync gave the default once and an admin removed it: keep
            # the Hub (M1), don't ask again.
            self.counts["hub_differs"] += 1
            writer.log("hub_differs", airtable_record_id=rid, hub_id=linked_id, subject=name, field="default", old_value="default", new_value=None)
        elif (
            not self.usable[rid]
            and writer.sync_default(rid, hu_linked) is None
            and self._asks_about_roles(rid, matched, hu_linked)
        ):
            dont, inputs, legacy = self._no_program_roles_inputs(rid)
            raise_(
                "no_program_roles",
                inputs=inputs,
                legacy=legacy,
                payload={
                    "airtable": airtable,
                    "hub_user": matched.describe() if matched else None,
                    "dont_sync_rows": dont,
                    "choices": ["assign_default", "skip"],
                },
                hub_id=matched_id,
            )

        # A remembered Link / Create new decides the match.
        if m.outcome == "item" and (m.kind, "") in answers:
            resolution, data = answers[(m.kind, "")]
            answered = answered_match(writer.index, rid, m.kind, resolution, data, m.payload)
            if answered is None:
                hold.append(m.kind)
                writer.log("answer_not_applicable", airtable_record_id=rid, subject=name, field=m.kind, old_value=resolution, new_value=data)
            else:
                m = answered

        # The HR merge, for the row the person is (or will be).
        plan = writer.plan_for(rid, m, fields)
        if plan is not None:
            self.raise_field_items(rid, plan, m, name, raise_, answers, hold)

        if hold:
            self.counts["held"] += 1
            self.held.add(rid)
            writer.log("held", airtable_record_id=rid, hub_id=linked_id, subject=name, new_value=sorted(set(hold)))
            writer.save_record(rid, fields, hub_id=linked_id)
            self.commit()
            return

        want_default = answers.get(("no_program_roles", ""), ("",))[0] == "assign_default"
        try:
            writer.apply(rid, fields, m, want_default=want_default, plan=plan, answers=answers)
        except (IntegrityError, RbacGraphError) as exc:
            self.refused(exc, rid, name)
            return
        if want_default and self.ctx.dry_run:
            self.defaulted.add(rid)
        self.commit()

    def raise_field_items(
        self, rid: str, plan: Plan, m: Match, name: str | None, raise_: Callable[..., None], answers: Answers, hold: list[str]
    ) -> None:
        """The merge's items (`field_item_specs`); every one holds the person
        unless a remembered answer clears it."""
        if plan.headshot_skipped:
            self.counts["headshot_skipped_no_r2"] += 1
            if not self.warned_no_r2:
                self.warned_no_r2 = True
                self.writer.log("headshot_skipped", field="headshot", new_value="R2 settings missing: the Headshot field is not synced this run.")
        for spec in field_item_specs(plan, m.user):
            raise_(spec.kind, field=spec.field, inputs=spec.inputs, payload=spec.payload, hub_id=spec.hub_id)
        answer = answers.get((EMAIL_CHANGE, ""))
        if plan.email_change is not None and answer is not None and answer[0] == "apply_keep_alias" and not plan.alias_offer:
            # The Hub has an alias now: the answer can't be applied as given.
            hold.append(EMAIL_CHANGE)
            del answers[(EMAIL_CHANGE, "")]
            self.writer.log("answer_not_applicable", airtable_record_id=rid, hub_id=m.user.id if m.user else None, subject=name, field=EMAIL_CHANGE, old_value=answer[0])

    # ── deleted from Airtable (M6) ──────────────────────────────────────

    def detect_deleted(self, seen: set[str]) -> None:
        raised: set[str] = set()
        for hu in list(self.writer.index.users):
            rid = hu.record_id
            if not rid or rid in seen or hu.is_deleted or hu.id is None:
                continue
            raised.add(rid)
            record = self.writer.records.get(rid)
            self.book.evaluate(rid, PERSON_KINDS + (USER_DELETED,))
            self.book.raise_item(
                rid,
                USER_DELETED,
                # The disappearance itself: a person who comes back and
                # leaves again is asked again (a Keep is not remembered
                # across a return).
                inputs={"last_seen_run_id": record.last_seen_run_id if record else None},
                subject=hu.name,
                hub_id=hu.id,
                payload={
                    "user": hu.describe(),
                    "synced_assignments": synced_assignments(self.db, hu.id),
                    "choices": ["remove_synced_access", "keep", "delete_user"],
                },
            )
            self.counts["deleted"] += 1
        # Records gone from Airtable whose row was unlinked or soft-deleted
        # meanwhile: their items have nothing left to ask.
        for rid in self.book.open_record_ids() - seen - raised:
            self.book.evaluate(rid, PERSON_KINDS + (USER_DELETED,))
        self.commit()

    # ── people made in the Hub (2-way; middleware plan §5.9) ────────────

    def _run_started_at(self) -> datetime | None:
        from app.db_v2.models.airtable_sync import AirtableSyncRunV2

        return self.db.query(AirtableSyncRunV2.started_at).filter(AirtableSyncRunV2.id == self.ctx.run_id).scalar()

    def _pending(self, hu: HubUser, entry: dict) -> None:
        """Rule 2: a marker that still waits is counted, not asked about
        again. A simulated one is `airtable_writes_pending`, an unknown one
        `airtable_writes_unknown` (the row may exist: a later run tells)."""
        self.counts[sent_markers.COUNT_UNKNOWN if sent_markers.is_unknown(entry) else "airtable_writes_pending"] += 1
        self.writer.log(
            "airtable_write_pending", airtable_record_id=hub_key(hu.id), hub_id=hu.id, subject=hu.name,
            field=sent_markers.ROW, old_value=entry.get("outcome"), new_value=entry.get("work_email"),
        )

    def hub_added(self) -> None:
        """After the step's matching and `detect_deleted`: every live `users`
        row is checked for `user_hub_added` on its `hub:<user id>` key, so a
        run that doesn't raise it (1-way, linked meanwhile, switched off, …)
        closes it. In a 2-way run it is raised for a person with a Work Email
        and no Record ID, unless:

          - a marker waits on their `user_hub` record (Rule 2): a simulated
            create while the Users switch is still off, or an unknown one
            this run can't settle yet (sent after the run started, this is a
            preview, or a row this run read holds an address the marker
            sent). Counted, not asked again (a simulated one of a person
            switched off since is not even counted)
          - this run read an Airtable row with one of their addresses, or a
            match item names them: those items are about the person already
          - their "Sync to Airtable" is off: never sent, never asked
            (`hub_people_not_sent`)

        An `unknown` marker sent BEFORE this run started, on a person the
        matching did not link and whose address is in no row this run read:
        the row is not there (`airtable_write_not_created`). The slim "sent
        once" marker stays and the person is asked about again.

        A marker whose person is gone, deleted or linked some other way is
        over: its record goes (`hub_record_dropped`).

        A person whose address is on the sync record of a Users row the Hub
        read once and no longer reads (they left, or the middleware hides
        them) is asked about with `seen_in_airtable` set: Accept Hub is not
        offered, since creating them could make a second row.

        A person whose setting is ON is not asked about but handed to
        `send_additions` (MW55), whatever their creation date, unless:

          - a name is missing, or `seen_in_airtable` is set
          - an earlier real attempt got no clear reply and no row was found
            (the slim "sent once" marker): a second try could make a second
            row, so an admin decides
          - an earlier attempt was refused (`payload.refused` on their open
            item, by a run or a click) and none of the four values changed
            since. One made while the switch was off (`live` false) stops
            the runs only until the switch is on

        Their simulated marker does not stop them once the switch is on
        (MW56, unlike D23), and a preview lists them even while it waits.

        `payload.refused` is carried forward at every refresh, whatever the
        setting, until one of the four values changes.

        Holds nothing. Neither answer is remembered by the item: Keep in Hub
        only is the setting (off), and an Accept Hub that ended without a
        link asks again (`accept_hub_spent`)."""
        ctx, writer = self.ctx, self.writer
        two_way = ctx.sync_mode == TWO_WAY
        settings = {
            uid: (first, last, send, created_at)
            for uid, first, last, send, created_at in self.db.query(
                UserV2.id, UserV2.first_name, UserV2.last_name, UserV2.send_to_airtable, UserV2.created_at
            ).filter(UserV2.airtable_record_id.is_(None), UserV2.is_deleted.is_(False))
        }
        sent: dict[int, AirtableSyncRecordV2] = {
            r.hub_id: r
            for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == USER_HUB).order_by(AirtableSyncRecordV2.id)
            if r.hub_id is not None
        }
        started_at = None if ctx.dry_run else self._run_started_at()
        # Every address a Users row ever read from Airtable held, with its
        # Record ID (the sync records are kept when a row goes).
        known: dict[str, str] = {}
        for record_id, known_record in sorted(writer.records.items()):
            latest = known_record.latest_airtable or {}
            for address in (latest.get("work_email"), latest.get("alias_email")):
                if isinstance(address, str) and _email(address):
                    known.setdefault(_email(address), record_id)
        for hu in list(writer.index.users):
            if hu.id is None:
                continue  # a person a preview would create
            rid = hub_key(hu.id)
            self.book.evaluate(rid, (USER_HUB_ADDED,))
            record = sent.pop(hu.id, None)
            if hu.is_deleted or hu.record_id:
                # Deleted, or linked (meanwhile, or by this run): an open item
                # closes, and a marker is over.
                if record is not None:
                    self._drop_hub_record(record, hu)
                continue
            entry = sent_markers.marker_of(record.hub_sent) if record is not None else None
            in_airtable = any(e in self.airtable_emails for e in hu.emails) or hu.id in self.named_in_items
            # The addresses a marker SENT (the person's may have changed
            # since): a row holding one of them may be the row it made.
            sent_here = entry is not None and any(
                _email(entry.get(key)) in self.airtable_emails
                for key in ("work_email", "alias_email")
                if isinstance(entry.get(key), str)
            )
            if (
                entry is not None
                and sent_markers.is_unknown(entry)
                and sent_markers.sent_before(entry, started_at)
                and not in_airtable
                and not sent_here
            ):
                # This run's read could have shown the row and did not.
                writer.log(
                    sent_markers.ACTION_NOT_CREATED, airtable_record_id=rid, hub_id=hu.id, subject=hu.name,
                    field=sent_markers.ROW, old_value=entry.get("work_email"), new_value=entry.get("cause"),
                )
                sent_markers.end_marker(record, sent_markers.REASON_NOT_CREATED)
                entry = None
            reopened = entry is not None and self.additions is not None and self.additions.reopened(entry, USERS_TABLE)
            first, last, send, created_at = settings.get(hu.id, (None, None, None, None))
            listable = two_way and bool(hu.work_email) and not in_airtable and hu.id in settings
            waiting = entry is not None and not reopened
            # A preview also lists a person who is on and was simulated already.
            shown_waiting = waiting and ctx.dry_run and listable and send is True and sent_markers.is_simulated(entry)
            if waiting and not shown_waiting:
                if send is not False or sent_markers.is_unknown(entry):  # switched off since: a simulated one waits for nothing
                    self._pending(hu, entry)
                continue
            if not listable:
                continue
            if send is False:
                self.counts["hub_people_not_sent"] += 1
                continue
            first, last = (first or "").strip() or None, (last or "").strip() or None
            payload = {
                "user_id": hu.id,
                "hub": hu.name,
                "first_name": first,
                "last_name": last,
                "work_email": hu.work_email,
                "alias_email": hu.alias_email,
                "send_to_airtable": send,
                # Without both names the row can't be created: Accept Hub is
                # not offered until an admin fills them in.
                "missing": [f for f, v in (("first_name", first), ("last_name", last)) if not v],
                # The Record ID of a Users row the Hub once read with one of
                # these addresses, and no longer reads (owner, 2026-12-20):
                # the person may still be in Airtable where the Hub can't see
                # them, so Accept Hub is not offered. An admin checks Airtable.
                "seen_in_airtable": next((known[e] for e in hu.emails if e in known), None),
                "airtable_table": "Users",
                "choices": [ACCEPT_HUB, KEEP_HUB],
            }
            refused = self._person_refusal(rid, payload)
            if refused is not None:
                payload["refused"] = refused
            if (
                send is True
                and self.additions is not None
                and not payload["missing"]
                and not payload["seen_in_airtable"]
                and (record is None or sent_markers.sent_once_of(record.hub_sent) is None)
                # A simulated refusal blocks only while the switch is off.
                and (refused is None or (not refused.get("live") and self.additions.live(USERS_TABLE)))
            ):
                self._queue_person(hu, rid, created_at, payload)
                continue
            if waiting:
                self._pending(hu, entry)
                continue
            if self._ask_person(hu, rid, payload) == "opened" and reopened:
                self.counts["simulated_writes_reopened"] += 1
                writer.log("simulated_write_reopened", airtable_record_id=rid, hub_id=hu.id, subject=hu.name, field=sent_markers.ROW)
        for record in sent.values():  # the person's row is gone altogether
            self._drop_hub_record(record, None)
        self.commit()

    def _person_refusal(self, rid: str, payload: dict) -> dict | None:
        """The refusal on the person's open item (two_way.person_refusal), as
        long as the four values that were refused are still theirs."""
        item = self.book.open_item(rid, USER_HUB_ADDED)
        refused = (item.payload or {}).get("refused") if item is not None else None
        values = refused.get("values") if isinstance(refused, dict) else None
        if not isinstance(values, dict) or any(values.get(k) != payload[k] for k in PERSON_VALUES):
            return None
        return refused

    def _ask_person(self, hu: HubUser, rid: str, payload: dict) -> str:
        outcome = self.book.raise_item(
            rid, USER_HUB_ADDED, inputs={"user_id": hu.id, "work_email": hu.work_email}, subject=hu.name, hub_id=hu.id,
            payload=payload, spent=(ACCEPT_HUB, KEEP_HUB),
        )
        if self.book.last_spent is not None:
            self.writer.log("accept_hub_spent", airtable_record_id=rid, hub_id=hu.id, subject=hu.name, old_value=self.book.last_spent[0])
        if outcome != "remembered":
            self.counts["hub_people_added"] += 1
        return outcome

    def _queue_person(self, hu: HubUser, rid: str, created_at: datetime, payload: dict) -> None:
        """A person the run creates in Airtable itself, with the click's own
        core and the values this run read."""
        from app.services.airtable_sync import two_way
        from app.services.airtable_sync.additions import Addition

        shown = {"name": hu.name, **{key: payload[key] for key in PERSON_VALUES}}

        def send(get_writer, log, actor) -> dict:
            return two_way.send_user_added(
                self.db, user_id=hu.id, shown=shown, key=rid, subject=hu.name, get_writer=get_writer, log=log, actor=actor
            )

        def ask(payload: dict) -> str:
            refused = payload.get("refused")
            if refused is not None and "values" not in refused:  # this run's own (Additions._failed)
                live = self.additions.live(USERS_TABLE)
                payload = {**payload, "refused": two_way.person_refusal(refused, shown, live=live)}
            return self._ask_person(hu, rid, payload)

        self.to_send.append(
            Addition(
                table=USERS_TABLE, created_at=created_at, order=hu.id, entity=ENTITY, rid=rid, kind=USER_HUB_ADDED,
                field="", subject=hu.name, hub_id=hu.id, payload=payload, send=send, ask=ask,
            )
        )

    def send_additions(self) -> None:
        """The step's last part, after its normal work is committed. A person
        created here is linked at once, but is not in this run's Airtable
        read: the Program Roles step leaves their assignments to the next run."""
        if self.additions is not None and self.to_send:
            self.additions.send_all(self, self.to_send)

    def _drop_hub_record(self, record: AirtableSyncRecordV2, hu: HubUser | None) -> None:
        self.writer.log(
            "hub_record_dropped", airtable_record_id=hu.record_id if hu is not None else None, hub_id=record.hub_id,
            subject=hu.name if hu is not None else None, field=sent_markers.ROW,
            old_value=(sent_markers.marker_of(record.hub_sent) or {}).get("outcome"),
        )
        if not self.ctx.dry_run:
            self.db.delete(record)
            self.db.flush()

    def run(self) -> dict:
        ctx = self.ctx
        valid: list[tuple[SnapshotRecord, str]] = []
        seen: set[str] = set()
        for rec in ctx.snapshot.users:
            self.counts["records"] += 1
            rid, name = rec.record_id, rec.fields.get("name")
            for address in (rec.fields.get("work_email"), rec.fields.get("alias_email")):
                if isinstance(address, str) and _email(address):
                    self.airtable_emails.add(_email(address))
            if not rid:
                self.counts["skipped"] += 1
                self.writer.log("skipped_no_record_id", subject=name, new_value=rec.api_id)
                continue
            if rid in seen:
                self.counts["skipped"] += 1
                self.writer.log("skipped_duplicate_record_id", airtable_record_id=rid, subject=name, new_value=rec.api_id)
                continue
            seen.add(rid)
            if not name:
                self.counts["skipped"] += 1
                self.held.add(rid)
                self.writer.log("skipped_no_name", airtable_record_id=rid, new_value=rec.api_id)
                continue
            valid.append((rec, rid))
        duplicates: dict[str, list[str]] = {}
        for rec, rid in valid:
            work = rec.fields.get("work_email")
            if work:
                duplicates.setdefault(work, []).append(rid)
        self.commit()
        for rec, rid in valid:
            self.sync_person(rec, rid, duplicates)
        self.detect_deleted(seen)
        self.hub_added()
        self.send_additions()

        ctx.state[HELD_PEOPLE] = set(self.held)
        ctx.state[DELETED_PEOPLE] = set(self.deleted_in_hub)
        if ctx.dry_run:
            ctx.state[VIRTUAL_USERS] = {hu.record_id: replace(hu) for hu in self.writer.index.users if hu.virtual and hu.record_id}
            ctx.state[DEFAULTED_PEOPLE] = set(self.defaulted)
        out = dict(self.counts)
        out.update(self.book.finish())
        self.commit()
        return dict(sorted(out.items()))


def users_step(ctx: RunContext) -> dict:
    return _UsersStep(ctx).run()
