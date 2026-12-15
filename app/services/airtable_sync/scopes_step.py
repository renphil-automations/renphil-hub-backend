"""The Clusters and Programs steps (plan v2 §3.3 C1–C3, §4.1, §8 steps 3–4;
v1 plan §5.2, K3, S1–S6).

Both steps run the same per-record scope logic (`_ScopeStep.sync_scope`):

  match    K3: by Record ID (`scopes.airtable_record_id`), else by a unique
           name (trimmed, case-insensitive) among scopes with NO Record ID
           that are not the universal, public or a system scope, and that
           HAVE a type (Cluster / Program). A linked scope is never matched
           by name, so one is never stolen. A plain Scope (type NULL) is
           Hub-only and never matched by name either
           (plan_scope_types_revert_2026-11-20 R6): a record named like one
           is held as `scope_name_taken` (R7). A Record ID set by hand on a
           NULL scope still links it (plan §6).
  create   no match → `rbac_service.create_scope` (not universal, no
           parents, this step's type, Origin "Airtable"), then
           `airtable_record_id` on the new row in the same transaction.
           `key` = slug of the name, `_2`… on a clash; made once and never
           changed (S2).
  link     first match by name → store the Record ID, set `type`, and
           Origin "Airtable" only when the scope has none (a Hub-made
           Cluster / Program keeps "Hub", plan §6). Origin is never read
           from Airtable and never merged (R8).
  rename   three-way on `name` (S3): Airtable changed, Hub didn't → rename;
           Hub changed only → keep, log `hub_differs` (and in 2-way, a
           `scope_name_hub_changed` item, below); both → item.
  deleted  a linked scope of this step's type whose Record ID is gone from
           Airtable → `scope_deleted` item with what uses it (S4).

`type` is written only on create and link, and never flipped: a matched
scope of the other type is a `scope_type_mismatch` item (v2 §4.1).

2-way (AI Docs/plan_airtable_two_way_sync_2026-11-14.md §5.3, §5.6.1, phase
2W-4): where `hub_differs` is logged, a run stamped 2-way also raises
`scope_name_hub_changed` (holds nothing; Accept Hub / Keep in Hub only; its
fingerprint includes the Hub name, so Keep in Hub only comes back only when
the Hub name changes again). In 1-way the kind is checked and never raised,
so the next 1-way run closes any still open (`auto_closed`). Rule 2: a name
Accept Hub sent (`hub_sent["name"]`) is confirmed when Airtable shows it
(`airtable_write_confirmed`), pending while the Hub still holds it and
Airtable doesn't (`airtable_write_pending`, no item), dropped once the Hub
changed again; a `kept` entry (Keep current on a 2-way conflict) stops the
item for that same decision. Only additions are ever written by a run
(2W-9A, additions.py); edits, deletes and put-backs wait for a click.

2-way, a cluster or program made in the Hub (2-way plan §5.6.3, phase 2W-5;
middleware plan §5.3): after the step's matching, `hub_added` raises
`scope_hub_added` (on `hub:<scope id>`, holds nothing; Accept Hub creates the
row at the click, two_way.accept_hub_scope_added) for every unlinked scope of
the step's type, programs only while the sink allows creating them
(`hub_programs_create_off` otherwise). A create the middleware answers links
the scope AT THE WRITE, by the id it returns: nothing waits for a run.

Only a create that was simulated, or whose outcome is unknown, leaves a
marker on the scope's `scope_hub` record (sent_markers.py; never a row id; an
entry without an `outcome` is old data and is ignored):
  - `simulated` (D23): pending (`airtable_writes_pending`), not asked again,
    until a row with the scope's name links it by name; with the switch on
    now it comes back as its item
  - `unknown`: the row is matched by the NAME THAT WAS SENT (kept in the
    marker) as well as by the scope's name now, so a Hub rename after the
    send can't make a second scope. Pending (`airtable_writes_unknown`)
    until the first real run that STARTED after the send and ran this step:
    if that run links it, the marker goes with the `hub:` record; if not,
    `airtable_write_not_created`, the slim `sent_once` marker stays (a run
    never sends it by itself) and the scope is asked about again. The marker
    is ended only in the step's LAST commit (`_apply_unknown`), so a step
    that fails leaves it untouched

2-way, cluster links (2-way plan §5.6.4, phase 2W-6): `_edges` raises
`cluster_edge_hub_added` (a hand-made cluster → program edge between two
linked scopes that "Cluster Record Id" doesn't list) and
`cluster_edge_hub_removed` (where `hub_differs` is logged for an edge), both
on the program, field = the cluster's Record Id; Accept Hub (two_way.
accept_hub_cluster_link) writes the program's full list. Rule 2 per cluster
on `hub_sent["cluster:<id>"]`.

Programs, on top: a row with no Cluster Record Id named like a cluster IS
that cluster (C2: an alias record, no scope). The alias is also REMEMBERED
(2W-4, owner 2026-11-22): a row with no Cluster Record Id whose record says
it is the alias of a cluster still in Airtable stays the alias when the two
names differ (logged `alias_name_differs`), so a rename that reached only
the cluster row never makes a duplicate program scope; in 2-way, when the
cluster row already agrees with the Hub, the alias row gets its own
`scope_name_hub_changed` (payload `alias_of`), whose Accept Hub renames only
that row. A row WITH one named like a
cluster → `scope_name_taken` (A-2); its parent set is three-way merged
against the base and the Hub's `airtable_sync` edges (C3); the text and the
"Program Cluster" link disagreeing is a log line only (D-6).

Names count as TAKEN case-insensitively (a scope "space" blocks a cluster
"Space"), the same comparison K3 matches with, although the column itself
is unique case-sensitively: two scopes differing only in case would be
indistinguishable in every picker.

One transaction per scope (and per added edge) through `ctx.commit()`. A
data problem the rbac services refuse (`RbacGraphError`) rolls back that
scope only, is logged `scope_error` / `edge_refused`, and the step goes on
(R3); anything else is a code error and fails the step.

Preview computes everything and writes only log rows: would-be scopes live
in an in-memory index, handed from the Clusters step to the Programs step
through `ctx.state[VIRTUAL_SCOPES]`, so a full preview shows the edges a
real run would add.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import func

from app.db_v2.models.airtable_sync import AirtableSyncRecordV2
from app.db_v2.models.resource_grant import ResourceGrantV2
from app.db_v2.models.role import RoleV2
from app.db_v2.models.role_assignment import RoleAssignmentV2
from app.db_v2.models.scope import ORIGIN_AIRTABLE, ORIGIN_HUB, ScopeEdgeV2, ScopeV2
from app.db_v2.models.user import UserV2
from app.services import rbac_service
from app.services.airtable_sync import sent_markers
from app.services.airtable_sync.items import ItemBook
from app.services.rbac_graph_service import RbacGraphError, create_scope_edge

if TYPE_CHECKING:
    from app.services.airtable_sync.additions import Addition
    from app.services.airtable_sync.airtable_reader import SnapshotRecord
    from app.services.airtable_sync.runner import RunContext

# ctx.state keys. VIRTUAL_SCOPES: a preview's would-be scopes — the Clusters
# step's for the Programs step's edges, then both steps' for the Program
# Roles step. PROGRAM_ALIASES: C2 alias Record ID → its cluster's Record Id,
# from the Programs step (a preview writes no alias records).
VIRTUAL_SCOPES = "virtual_scopes"
PROGRAM_ALIASES = "program_aliases"

HUB_CHANGED = "scope_name_hub_changed"  # 2-way only (2-way plan §5.6.1)
# 2-way only (2-way plan §5.6.3, 2W-5). Its items live on `hub:<scope id>`
# (the scope has no Airtable record), so it is NOT one of SCOPE_KINDS, which
# are checked per Airtable record: `_ScopeStep.hub_added` checks it.
HUB_ADDED = "scope_hub_added"
SCOPE_HUB = "scope_hub"  # the `hub:` records' entity for scopes (§5.3)
ROW = sent_markers.ROW  # the hub_sent key of a row the Hub sent without getting it linked
# In `base` of a `program` record: the Hub created this row (two_way.
# _link_created_scope), so it is a program, never a C2 alias.
HUB_CREATED = "hub_created"
SCOPE_KINDS = (
    "scope_type_mismatch",
    "scope_ambiguous_match",
    "scope_name_taken",
    "scope_name_conflict",
    HUB_CHANGED,
    "scope_deleted",
)
NAME_KINDS = ("scope_name_taken", "scope_name_conflict", HUB_CHANGED)
TWO_WAY = "two_way"
ACCEPT_HUB = "accept_hub"
NAME = "name"  # the hub_sent key of a scope name
# Cluster links (2-way plan §5.6.4, 2W-6). All on the PROGRAM's record, field
# = the cluster's Record Id. The two `_hub_` kinds are 2-way only.
EDGE_REMOVED = "cluster_edge_removed"
HUB_EDGE_ADDED = "cluster_edge_hub_added"
HUB_EDGE_REMOVED = "cluster_edge_hub_removed"
LINK_KINDS = (EDGE_REMOVED, HUB_EDGE_ADDED, HUB_EDGE_REMOVED)
EDGE_KINDS = ("unknown_cluster", *LINK_KINDS)
# hub_sent on the program's `program` record (Rule 2): one entry per cluster
# under `cluster:<Record Id>` ({op: add / remove, list, simulated, at, by,
# item_id} or {kept: True, ...}). No other key is read. An entry of the
# bridge design (it holds the bridge `text`) is old data: not read, and left
# as it is (sent_markers.is_old_link_entry).
LINK_PREFIX = sent_markers.LINK_PREFIX
ADD, REMOVE = "add", "remove"


def link_key(cluster_record_id: str) -> str:
    return LINK_PREFIX + cluster_record_id


def link_entries(hub_sent: dict | None) -> dict[str, dict]:
    """The program's per-cluster hub_sent entries, by cluster Record Id.
    Old entries (the bridge design) are not among them."""
    return {
        k[len(LINK_PREFIX):]: v
        for k, v in (hub_sent or {}).items()
        if k.startswith(LINK_PREFIX) and isinstance(v, dict) and not sent_markers.is_old_link_entry(v)
    }


def contradicted_links(live: Iterable[str], entries: dict[str, dict]) -> list[str]:
    """The clusters whose WRITTEN add / remove the live list no longer
    shows. A written change is in Airtable from the moment it is sent (one
    update of the list), so this means someone changed the list in Airtable
    since: it must never be folded back into a later list. (A simulated
    entry was never sent, a `kept` one sent nothing: neither can be
    contradicted.)"""
    now = set(live)
    out = []
    for c, e in entries.items():
        if e.get("kept") or e.get("simulated"):
            continue
        op = e.get("op")
        if (op == ADD and c not in now) or (op == REMOVE and c in now):
            out.append(c)
    return sorted(out)


def full_link_list(
    live: Iterable[str], entries: dict[str, dict], *, add: str | None = None, remove: str | None = None
) -> list[str]:
    """The program's FULL intended cluster list (§5.6.4; an update replaces
    the whole list, D27): the live "Cluster Record Id" ids, plus the
    adds already sent and still pending, minus the removals still pending,
    plus or minus this change. Order kept (pending adds by when they were
    sent), no duplicates. `kept` entries sent nothing and count for nothing."""
    sent = [(e.get("at") if isinstance(e.get("at"), str) else "", c, e) for c, e in entries.items() if not e.get("kept")]
    removes = {c for _at, c, e in sent if e.get("op") == REMOVE}
    out = [c for c in dict.fromkeys(live) if c not in removes]
    for _at, c, e in sorted(sent, key=lambda t: (t[0], t[1])):
        if e.get("op") == ADD and c not in out:
            out.append(c)
    if add is not None and add not in out:
        out.append(add)
    if remove is not None:
        out = [c for c in out if c != remove]
    return out


def real_link_entries(entries: dict[str, dict]) -> dict[str, dict]:
    """The entries that count once the scopes switch is ON: a SIMULATED one
    was never sent, so no list may carry it along (D23; 2W-9A)."""
    return {c: e for c, e in entries.items() if not e.get("simulated")}


# 2W-9A: hub_sent on the program's record, per cluster: the hand-made edge
# Airtable once listed and then dropped. Putting back what Airtable deleted is
# a decision, so that very edge is never sent by a run (§5.17).
DROPPED_PREFIX = "airtable_dropped:"


def edge_mark(edge_id: int, created_at: datetime | None) -> list:
    if created_at is not None and created_at.tzinfo is not None:
        created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
    return [edge_id, created_at.isoformat() if created_at is not None else None]


SYNC_EDGE = "airtable_sync"
KEY_MAX = 64  # scopes.key
PEOPLE_LISTED = 50  # in a scope_deleted payload


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def name_key(name: str) -> str:
    """K3's comparison: trimmed, case-insensitive."""
    return name.strip().casefold()


def linked_base(name: str, scope_type: str | None, marker: Any) -> dict:
    """A scope record's base when the scope is linked to a row by name.
    `marker`: the scope's own row marker, if it has one. A PROGRAM whose
    create has an unknown outcome is being settled by this link, so the row
    is the Hub's (`HUB_CREATED`, as a create that links at the click sets
    it). Never for any other link: a hand-made program is as any row."""
    base: dict = {"name": name}
    if scope_type == "program" and sent_markers.is_unknown(marker):
        base[HUB_CREATED] = True
    return base


def hub_key(scope_id: int) -> str:
    """The `airtable_record_id` of a scope's `hub:` record and of its
    `scope_hub_added` item (two_way.hub_record_id, §5.3)."""
    return f"hub:{int(scope_id)}"


def slugify(name: str) -> str:
    """Lowercase ASCII, one `_` for every run of anything else, at most 64
    characters. Accents fold to their letter (é → e); other non-ASCII drops."""
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")
    return slug[:KEY_MAX].rstrip("_") or "scope"


# ---------------------------------------------------------
# The Hub's scopes, as the steps see them
# ---------------------------------------------------------


@dataclass
class HubScope:
    id: int | None  # None: a scope a preview would create
    key: str
    name: str
    type: str | None
    record_id: str | None
    # The universal, public or a system scope: never matched by name.
    reserved: bool = False
    # Created, linked or renamed by a preview (exists only in memory).
    virtual: bool = False


class ScopeIndex:
    """Every scope, indexed by id, Record ID, name and key. Loaded fresh per
    step (plus a preview's virtual overlay) and kept current as the step
    creates, links and renames."""

    def __init__(self, scopes: Iterable[HubScope]) -> None:
        self.scopes: list[HubScope] = []
        self.by_id: dict[int, HubScope] = {}
        self.by_record_id: dict[str, HubScope] = {}
        self._by_name: dict[str, list[HubScope]] = {}
        self.keys: set[str] = set()
        for hs in scopes:
            self.add(hs)

    @classmethod
    def load(cls, db, overlay: Iterable[HubScope] = ()) -> ScopeIndex:
        rows = db.query(
            ScopeV2.id,
            ScopeV2.key,
            ScopeV2.name,
            ScopeV2.type,
            ScopeV2.airtable_record_id,
            ScopeV2.is_universal,
            ScopeV2.is_public,
            ScopeV2.is_system,
        ).all()
        index = cls(
            HubScope(id=r[0], key=r[1], name=r[2], type=r[3], record_id=r[4], reserved=bool(r[5] or r[6] or r[7]))
            for r in rows
        )
        for hs in overlay:
            current = index.by_id.get(hs.id) if hs.id is not None else None
            if current is None:
                index.add(replace(hs))
            else:
                index.update(current, name=hs.name, type=hs.type, record_id=hs.record_id, virtual=True)
        return index

    def add(self, hs: HubScope) -> None:
        self.scopes.append(hs)
        if hs.id is not None:
            self.by_id[hs.id] = hs
        if hs.record_id:
            self.by_record_id[hs.record_id] = hs
        self._by_name.setdefault(name_key(hs.name), []).append(hs)
        self.keys.add(hs.key)

    def update(self, hs: HubScope, *, name: str | None = None, type: str | None = None, record_id: str | None = None, virtual: bool = False) -> None:
        if name is not None and name != hs.name:
            self._by_name[name_key(hs.name)].remove(hs)
            hs.name = name
            self._by_name.setdefault(name_key(name), []).append(hs)
        if record_id is not None and record_id != hs.record_id:
            hs.record_id = record_id
            self.by_record_id[record_id] = hs
        if type is not None:
            hs.type = type
        hs.virtual = hs.virtual or virtual

    def named(self, name: str) -> list[HubScope]:
        return list(self._by_name.get(name_key(name), ()))

    def unlinked_named(self, name: str) -> list[HubScope]:
        """K3 step 2's candidates: same name, no Record ID, not reserved, and
        typed. A NULL-type scope is never a candidate (R6); `taken_by` still
        sees it, so the record is held as `scope_name_taken` (R7)."""
        return [
            hs
            for hs in self.named(name)
            if hs.record_id is None and not hs.reserved and hs.type is not None
        ]

    def unique_key(self, name: str) -> str:
        base = slugify(name)
        key, n = base, 1
        while key in self.keys:
            n += 1
            suffix = f"_{n}"
            key = base[: KEY_MAX - len(suffix)] + suffix
        return key


def _describe(hs: HubScope) -> dict:
    return {"scope_id": hs.id, "name": hs.name, "key": hs.key, "type": hs.type, "airtable_record_id": hs.record_id}


# ---------------------------------------------------------
# Shared per-step machinery
# ---------------------------------------------------------


class _ScopeStep:
    """One step's state: the scope index, this entity's sync records, its
    item book and its counts."""

    def __init__(self, ctx: RunContext, *, entity: str, scope_type: str, table: str, created_action: str) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.entity = entity
        self.type = scope_type
        self.table = table
        self.created_action = created_action
        self.counts: Counter[str] = Counter()
        self.book = ItemBook(ctx, entity)
        self.index = ScopeIndex.load(self.db, ctx.state.get(VIRTUAL_SCOPES, ()) if ctx.dry_run else ())
        self._load_records()
        # `unknown` markers this run ends without a link: scope id → the
        # entry's `at` (decided in `hub_added`, applied in the last commit).
        self.not_created: dict[int, Any] = {}
        self._load_sent()
        self.pending_counted: set[int] = set()
        # The rows of this step's table this run matched, by name: name key
        # → Record IDs (`sync_scope`; `_sent_row_is_here`).
        self.rows_named: dict[str, list[str]] = {}
        # Names that block this step's scopes besides the Hub's own (the
        # Programs step adds the snapshot's cluster names, A-2).
        self.reserved_names: dict[str, str] = {}
        # 2W-9A (§5.17): what this run may send by itself (None in 1-way), and
        # the additions found so far, sent once the step's work is committed.
        self.additions = getattr(ctx, "additions", None)
        self.to_send: list[Addition] = []

    def _load_records(self) -> None:
        self.records: dict[str, AirtableSyncRecordV2] = {
            r.airtable_record_id: r
            for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == self.entity)
        }

    def _load_sent(self) -> None:
        """This type's markers (sent_markers.py): the `scope_hub` records
        whose `hub_sent["row"]` has an outcome, by scope id. An entry without
        one (old data) is not read. `sent_names`: the name each `unknown`
        marker SENT → its scope ids, for name matching (`_unlinked`).
        `sent_once`: the scopes (of any type) whose send ended without a
        link: never sent by a run again."""
        self.sent: dict[int, AirtableSyncRecordV2] = {}
        self.sent_names: dict[str, list[int]] = {}
        self.sent_once: set[int] = set(self.not_created)
        for r in self.db.query(AirtableSyncRecordV2).filter(AirtableSyncRecordV2.entity == SCOPE_HUB).order_by(AirtableSyncRecordV2.id):
            if r.hub_id is None:
                continue
            if sent_markers.sent_once_of(r.hub_sent) is not None:
                self.sent_once.add(r.hub_id)
            entry = sent_markers.marker_of(r.hub_sent)
            if entry is None or entry.get("type") != self.type:
                continue
            if r.hub_id in self.not_created and self.not_created[r.hub_id] == entry.get("at"):
                continue  # ended by this run already (in memory)
            self.sent[r.hub_id] = r
            value = entry.get("value")
            if sent_markers.is_unknown(entry) and isinstance(value, str) and value.strip():
                self.sent_names.setdefault(name_key(value), []).append(r.hub_id)

    def _marker(self, scope_id: int | None) -> dict | None:
        record = self.sent.get(scope_id) if scope_id is not None else None
        return sent_markers.marker_of(record.hub_sent) if record is not None else None

    def _drop_sent(self, record: AirtableSyncRecordV2) -> None:
        """The scope is linked (or gone): its `hub:` record goes, the normal
        record takes over (§5.3). Real runs only."""
        self.sent.pop(record.hub_id, None)
        for ids in self.sent_names.values():
            if record.hub_id in ids:
                ids.remove(record.hub_id)
        if not self.ctx.dry_run:
            self.db.delete(record)
            self.db.flush()

    def _count_pending(self, scope_id: int, name: str | None, entry: dict) -> None:
        """Rule 2: a marker that still waits is counted once per run, not
        asked about again and not skipped silently. A simulated one is
        `airtable_writes_pending`; an unknown one `airtable_writes_unknown`
        (the row may exist: a later run tells)."""
        if scope_id in self.pending_counted:
            return
        self.pending_counted.add(scope_id)
        self.counts[sent_markers.COUNT_UNKNOWN if sent_markers.is_unknown(entry) else "airtable_writes_pending"] += 1
        self.log(
            "airtable_write_pending", airtable_record_id=hub_key(scope_id), hub_id=scope_id, subject=name, field=ROW,
            old_value=entry.get("outcome"), new_value=entry.get("value"),
        )

    def _run_started_at(self) -> datetime | None:
        from app.db_v2.models.airtable_sync import AirtableSyncRunV2

        return self.db.query(AirtableSyncRunV2.started_at).filter(AirtableSyncRunV2.id == self.ctx.run_id).scalar()

    def _started(self) -> datetime | None:
        """When this run started, read once. None in a preview."""
        if self.ctx.dry_run:
            return None
        if not hasattr(self, "_started_at"):
            self._started_at = self._run_started_at()
        return self._started_at

    def _apply_unknown(self) -> None:
        """The step's last write, in its last commit: end the `unknown`
        markers this run could not link (`hub_added`), so a step that failed
        before left them untouched. `airtable_write_not_created`; the slim
        "sent once" marker stays, so a run never sends the scope by itself.
        The marker must still be the one that was decided on, and the scope
        still unlinked.

        Also here: a marker of this type whose scope is gone, or was linked
        some other way (a Record ID set by hand), is over: its `hub:` record
        goes (`hub_record_dropped`)."""
        if self.ctx.dry_run:
            return
        for sid, record in list(self.sent.items()):
            hs = self.index.by_id.get(sid)
            if hs is None or hs.record_id:
                self.log(
                    "hub_record_dropped", airtable_record_id=hs.record_id if hs is not None else None, hub_id=sid,
                    subject=hs.name if hs is not None else None, field=ROW,
                    old_value=(self._marker(sid) or {}).get("outcome"),
                )
                self._drop_sent(record)
        if not self.not_created:
            return
        for record in (
            self.db.query(AirtableSyncRecordV2)
            .filter(AirtableSyncRecordV2.entity == SCOPE_HUB, AirtableSyncRecordV2.hub_id.in_(sorted(self.not_created)))
            .order_by(AirtableSyncRecordV2.id)
        ):
            entry = sent_markers.marker_of(record.hub_sent)
            if entry is None or not sent_markers.is_unknown(entry) or entry.get("at") != self.not_created[record.hub_id]:
                continue
            hs = self.index.by_id.get(record.hub_id)
            if hs is None or hs.record_id:
                continue
            self.log(
                sent_markers.ACTION_NOT_CREATED, airtable_record_id=hub_key(hs.id), hub_id=hs.id, subject=hs.name, field=ROW,
                old_value=entry.get("value"), new_value=entry.get("cause"),
            )
            sent_markers.end_marker(record, sent_markers.REASON_NOT_CREATED)
        self.db.flush()

    # ── transactions ────────────────────────────────────────────────────

    def commit(self) -> None:
        self.ctx.commit()
        self.book.committed()

    def refused(self, exc: RbacGraphError, action: str, **log: Any) -> None:
        """A service refused one scope's (or edge's) write: undo just that
        transaction, log why, carry on (R3)."""
        self.reload()
        self.counts["errors"] += 1
        self.log(action, old_value=exc.code, new_value=exc.message, **log)
        self.commit()

    def reload(self) -> None:
        """Roll back to the last commit and read the Hub's side again."""
        self.db.rollback()
        self.book.rolled_back()
        self.index = ScopeIndex.load(self.db)
        self._load_records()
        self._load_sent()

    # ── 2-way: simulated entries whose switch is on now (D23, 2W-9A) ────

    def _reopened(self, entry: Any) -> bool:
        return self.additions is not None and self.additions.reopened(entry, "scopes")

    def _log_reopened(self, rid: str, hub_id: int | None, subject: str | None, field: str) -> None:
        self.counts["simulated_writes_reopened"] += 1
        self.log("simulated_write_reopened", airtable_record_id=rid, hub_id=hub_id, subject=subject, field=field)

    def log(self, action: str, **kw: Any) -> None:
        self.ctx.log(self.entity, action, **kw)

    # ── sync records ────────────────────────────────────────────────────

    def base_of(self, rid: str, hs: HubScope | None) -> dict | None:
        """The agreed base for this record's scope, or None on a first link
        (no record, or the record pointed at another scope)."""
        record = self.records.get(rid)
        if record is None or hs is None or hs.id is None or record.hub_id != hs.id or not record.base:
            return None
        return dict(record.base)

    _KEEP = object()

    def save_record(self, rid: str, rec: SnapshotRecord, *, hub_id: int | None, base: Any = _KEEP) -> None:
        """Real runs only: latest Airtable values, hub_id, last seen run and,
        when given, a new base."""
        if self.ctx.dry_run:
            return
        record = self.records.get(rid)
        if record is None:
            record = AirtableSyncRecordV2(entity=self.entity, airtable_record_id=rid)
            self.db.add(record)
            self.records[rid] = record
        record.hub_id = hub_id
        record.latest_airtable = dict(rec.fields)
        record.last_seen_run_id = self.ctx.run_id
        if base is not self._KEEP:
            record.base = base

    # ── names ───────────────────────────────────────────────────────────

    def taken_by(self, name: str, *, exclude: HubScope | None = None) -> dict | None:
        """Who already has this name (case-insensitively), or None."""
        for hs in self.index.named(name):
            if hs is not exclude:
                return {"kind": "scope", **_describe(hs)}
        reserved = self.reserved_names.get(name_key(name))
        if reserved is not None:
            return {"kind": "cluster", "cluster_record_id": reserved}
        return None

    def name_taken(self, rid: str, name: str, taken: dict, *, reason: str, hs: HubScope | None = None) -> None:
        self.counts["held"] += 1
        self.book.raise_item(
            rid,
            "scope_name_taken",
            inputs=name,
            subject=name,
            hub_id=hs.id if hs else None,
            payload={
                "airtable_name": name,
                "reason": reason,  # create / rename / cluster_name (A-2)
                "current_name": hs.name if hs else None,
                "taken_by": taken,
            },
        )

    # ── the per-record scope logic ──────────────────────────────────────

    def sync_scope(self, rec: SnapshotRecord, rid: str, name: str) -> HubScope | None:
        """Match, create, link or rename one record's scope. Returns the
        scope (virtual in a preview) when the record has one afterwards and
        it isn't held by a type mismatch; None otherwise (held, ambiguous,
        name taken). One transaction, committed here."""
        book = self.book
        book.evaluate(rid, ("scope_deleted", "scope_type_mismatch", "scope_ambiguous_match"))
        self.rows_named.setdefault(name_key(name), []).append(rid)
        hs = self.index.by_record_id.get(rid)
        try:
            if hs is not None:
                return self._linked(rec, rid, name, hs)
            return self._unlinked(rec, rid, name)
        except RbacGraphError as exc:
            self.refused(exc, "scope_error", airtable_record_id=rid, subject=name)
            return None

    def _type_ok(self, rec: SnapshotRecord, rid: str, name: str, hs: HubScope) -> bool:
        """A scope of the other type never becomes this record's: the item
        holds the record (no link, no rename, no edges)."""
        if hs.type in (None, self.type):
            return True
        self.counts["held"] += 1
        self.book.raise_item(
            rid,
            "scope_type_mismatch",
            inputs={"table": self.entity},
            subject=name,
            hub_id=hs.id,
            payload={"airtable_table": self.table, "expected_type": self.type, "scope": _describe(hs)},
        )
        # Linked by Record ID: that IS the record's scope. Matched by name
        # only: it never became the record's.
        self.save_record(rid, rec, hub_id=hs.id if hs.record_id == rid else None)
        self.commit()
        return False

    def _linked(self, rec: SnapshotRecord, rid: str, name: str, hs: HubScope) -> HubScope | None:
        if not self._type_ok(rec, rid, name, hs):
            return None
        self.book.evaluate(rid, NAME_KINDS)
        if hs.type is None:  # Record ID set by hand: the sync's from now on
            self._set_link(hs, rid)
            self.log("linked", airtable_record_id=rid, hub_id=hs.id, subject=name, field="type", new_value=self.type)
            self.counts["linked"] += 1
        base = self.base_of(rid, hs)
        base_name = base.get("name") if base else None
        sent = self._name_sent(rid, hs, name)
        if base_name is None:
            # First link by Record ID: Airtable's name becomes the base.
            if hs.name != name:
                self._hub_changed(rid, hs, name, name, sent)
            self.save_record(rid, rec, hub_id=hs.id, base={**(base or {}), "name": name})
        elif name == base_name:
            if hs.name != base_name:
                self._hub_changed(rid, hs, base_name, name, sent)
            else:
                self.counts["unchanged"] += 1
            self.save_record(rid, rec, hub_id=hs.id)
        elif hs.name == base_name:
            taken = self.taken_by(name, exclude=hs)
            if taken is not None:
                self.name_taken(rid, name, taken, reason="rename", hs=hs)
                self.save_record(rid, rec, hub_id=hs.id)
            else:
                old = hs.name
                if not self.ctx.dry_run:
                    rbac_service.update_scope(self.db, hs.id, name=name, description=None, description_provided=False)
                self.index.update(hs, name=name, virtual=self.ctx.dry_run)
                self.log("scope_renamed", airtable_record_id=rid, hub_id=hs.id, subject=name, field="name", old_value=old, new_value=name)
                self.counts["renamed"] += 1
                self.save_record(rid, rec, hub_id=hs.id, base={**base, "name": name})
        elif hs.name == name:
            # Both sides made the same change: agree, move the base forward.
            self.counts["unchanged"] += 1
            self.save_record(rid, rec, hub_id=hs.id, base={**base, "name": name})
        else:
            outcome = self.book.raise_item(
                rid,
                "scope_name_conflict",
                inputs=name,
                subject=name,
                hub_id=hs.id,
                payload={
                    "scope_id": hs.id,
                    "base": base_name,
                    "airtable": name,
                    "hub": hs.name,
                    "choices": ["accept_airtable", "keep_current"],
                },
            )
            answer = self.book.answer(rid, "scope_name_conflict") if outcome == "remembered" else None
            if answer is not None and answer[0] == ACCEPT_HUB:
                # A remembered Accept Hub, explicitly (2-way plan §5.4): never
                # an Airtable call. Its Hub side is Keep current's (Rule 1):
                # the Hub is kept, the base takes Airtable's value.
                self.log("hub_differs", airtable_record_id=rid, hub_id=hs.id, subject=name, field="name", old_value=name, new_value=hs.name)
                self.counts["hub_differs"] += 1
                self.save_record(rid, rec, hub_id=hs.id, base={**base, "name": name})
            else:
                self.counts["held"] += 1
                self.save_record(rid, rec, hub_id=hs.id)
        self.commit()
        return hs

    def _unlinked(self, rec: SnapshotRecord, rid: str, name: str) -> HubScope | None:
        book = self.book
        candidates = self.index.unlinked_named(name)
        # A scope whose create has an unknown outcome is ALSO matched by the
        # name that was sent (its marker's), whatever the Hub calls it now:
        # this row may be the one that create made.
        for sid in self.sent_names.get(name_key(name), ()):
            hs = self.index.by_id.get(sid)
            if hs is not None and hs.record_id is None and not hs.reserved and hs.type is not None and hs not in candidates:
                candidates.append(hs)
        if len(candidates) > 1:
            self.counts["held"] += 1
            book.raise_item(
                rid,
                "scope_ambiguous_match",
                inputs=name,
                subject=name,
                payload={
                    "airtable_name": name,
                    "candidates": [_describe(c) for c in candidates],
                    # No create_new (owner, 2026-10-22): the candidates own
                    # the name case-insensitively, so it would be taken.
                    "choices": ["link", "skip"],
                },
            )
            self.save_record(rid, rec, hub_id=None)
            self.commit()
            return None
        if candidates:
            hs = candidates[0]
            if not self._type_ok(rec, rid, name, hs):
                return None
            book.evaluate(rid, NAME_KINDS)
            self._set_link(hs, rid)
            self.log("linked", airtable_record_id=rid, hub_id=hs.id, subject=name, old_value=hs.name, new_value=rid)
            self.counts["linked"] += 1
            sent = self.sent.get(hs.id)
            base = linked_base(name, self.type, self._marker(hs.id))
            if sent is not None:
                # Its marker is over: a simulated create whose name a row
                # made by hand took, or an unknown one whose row is here.
                self.log(
                    "hub_record_dropped", airtable_record_id=rid, hub_id=hs.id, subject=name, field=ROW,
                    old_value=(self._marker(hs.id) or {}).get("outcome"),
                )
                self._drop_sent(sent)
            if hs.name != name:
                self._hub_changed(rid, hs, name, name)
            self.save_record(rid, rec, hub_id=hs.id, base=base)
            self.commit()
            return hs

        book.evaluate(rid, NAME_KINDS)
        taken = self.taken_by(name)
        if taken is not None:
            self.name_taken(rid, name, taken, reason="cluster_name" if taken["kind"] == "cluster" else "create")
            self.save_record(rid, rec, hub_id=None)
            self.commit()
            return None
        return self._create(rec, rid, name)

    def _create(self, rec: SnapshotRecord, rid: str, name: str) -> HubScope:
        key = self.index.unique_key(name)
        if self.ctx.dry_run:
            hs = HubScope(id=None, key=key, name=name, type=self.type, record_id=rid, virtual=True)
        else:
            created = rbac_service.create_scope(
                self.db,
                key=key,
                name=name,
                description=None,
                is_universal=False,
                scope_type=self.type,
                origin=ORIGIN_AIRTABLE,
            )
            row = self.db.get(ScopeV2, created["id"])
            row.airtable_record_id = rid
            self.db.flush()
            hs = HubScope(id=row.id, key=key, name=name, type=self.type, record_id=rid)
        self.log(self.created_action, airtable_record_id=rid, hub_id=hs.id, subject=name, new_value={"key": key, "name": name})
        self.counts["created"] += 1
        self.save_record(rid, rec, hub_id=hs.id, base={"name": name})
        self.commit()
        self.index.add(hs)  # only once committed
        return hs

    def _set_link(self, hs: HubScope, rid: str) -> None:
        if not self.ctx.dry_run:
            row = self.db.get(ScopeV2, hs.id)
            row.airtable_record_id = rid
            row.type = self.type
            if row.origin is None:  # a Hub-made scope keeps "Hub" (plan §6)
                row.origin = ORIGIN_AIRTABLE
            row.updated_at = _utc_now()
            self.db.flush()
        self.index.update(hs, record_id=rid, type=self.type, virtual=self.ctx.dry_run)

    def _hub_differs(self, rid: str, hs: HubScope, base_name: str, airtable_name: str) -> None:
        self.counts["hub_differs"] += 1
        self.log("hub_differs", airtable_record_id=rid, hub_id=hs.id, subject=airtable_name, field="name", old_value=base_name, new_value=hs.name)

    # ── 2-way: Hub-only name changes (2-way plan §5.3, §5.6.1) ──────────

    def _name_sent(self, rid: str, hs: HubScope, airtable_name: str) -> str | None:
        """Rule 2 for this record's name: what an Accept Hub sent (or a Keep
        current kept), checked against this run's Airtable name and the
        Hub's. Returns "pending" (sent, the Hub still holds it, Airtable
        doesn't show it yet), "kept" (the same decision still stands) or
        None. Confirmed, superseded and spent entries are cleared (real runs
        only: a preview changes nothing). Never calls Airtable."""
        record = self.records.get(rid)
        if record is None or hs.id is None or record.hub_id != hs.id:
            return None
        entry = (record.hub_sent or {}).get(NAME)
        if not isinstance(entry, dict):
            return None
        value = entry.get("value")
        log = {"airtable_record_id": rid, "hub_id": hs.id, "subject": airtable_name, "field": "name"}
        if entry.get("kept"):
            if hs.name == value and airtable_name != value:
                return "kept"
            if hs.name != value:  # asked again: the Hub changed since
                self.log("hub_kept_superseded", **log, old_value=value, new_value=hs.name)
            # (or the two sides agree now: nothing left to remember)
        elif airtable_name == value:
            self.counts["airtable_writes_confirmed"] += 1
            self.log("airtable_write_confirmed", **log, old_value=entry.get("airtable_before"), new_value=value)
        elif hs.name == value:
            if self._reopened(entry):  # D23: its item comes back, the entry stays
                return "reopened"
            self.counts["airtable_writes_pending"] += 1
            return "pending"
        else:
            self.log("airtable_write_superseded", **log, old_value=value, new_value=airtable_name)
        if not self.ctx.dry_run:
            remaining = {k: v for k, v in (record.hub_sent or {}).items() if k != NAME}
            record.hub_sent = remaining or None
        return None

    def _hub_changed(
        self, rid: str, hs: HubScope, base_name: str, airtable_name: str, sent: str | None = None, *, alias_of: str | None = None
    ) -> None:
        """Only the Hub's name differs from the agreed one. Always the
        `hub_differs` log row (unless an Accept Hub is still on its way:
        `airtable_write_pending`); in a 2-way run, also the item."""
        if sent == "pending":
            self.log("airtable_write_pending", airtable_record_id=rid, hub_id=hs.id, subject=airtable_name, field="name", old_value=airtable_name, new_value=hs.name)
            return
        self._hub_differs(rid, hs, base_name, airtable_name)
        if sent == "kept" or self.ctx.sync_mode != TWO_WAY or hs.id is None:
            return
        inputs: dict[str, Any] = {"airtable": airtable_name, "hub": hs.name}
        payload: dict[str, Any] = {
            "scope_id": hs.id,
            "base": base_name,
            "airtable": airtable_name,
            "hub": hs.name,
            "choices": ["accept_hub", "keep_hub"],
        }
        if alias_of is not None:
            inputs["alias_of"] = payload["alias_of"] = alias_of
        # A simulated send that comes back (D23): its own Accept Hub is spent.
        spent = (ACCEPT_HUB,) if sent == "reopened" else ()
        outcome = self.book.raise_item(rid, HUB_CHANGED, inputs=inputs, subject=airtable_name, hub_id=hs.id, payload=payload, spent=spent)
        if sent == "reopened" and outcome == "opened":
            self._log_reopened(rid, hs.id, airtable_name, NAME)
        answer = self.book.answer(rid, HUB_CHANGED) if outcome == "remembered" else None
        if answer is not None and answer[0] == ACCEPT_HUB:
            # A remembered Accept Hub, explicitly (§5.4): a run never calls
            # Airtable, so it is left as Keep in Hub only is.
            self.log("accept_hub_not_repeated", airtable_record_id=rid, hub_id=hs.id, subject=airtable_name, field="name", old_value=airtable_name, new_value=hs.name)

    # ── 2-way: a cluster or program made in the Hub (§5.6.3, 2W-5) ──────

    def _sent_row_is_here(self, entry: dict) -> bool:
        """Whether a row of this run's table carries the name this marker
        SENT and no scope is linked to it: it may be the very row that
        create made, held by the matching (several Hub scopes could be its
        scope, a type mismatch, …). Such a marker is not "not created"."""
        value = entry.get("value")
        if not isinstance(value, str) or not value.strip():
            return False
        return any(self.index.by_record_id.get(rid) is None for rid in self.rows_named.get(name_key(value), ()))

    def hub_added(self, table_names: set[str]) -> None:
        """After the step's normal matching: every live scope of this step's
        type with no Record ID (never a plain Scope, never the universal,
        public or a system scope) is checked for `scope_hub_added` on its
        `hub:<scope id>` key, so a run that doesn't raise it (1-way, linked
        meanwhile, …) closes it. In a 2-way run it is raised unless:

          - a marker waits for it (Rule 2): a simulated create, counted
            `airtable_writes_pending`; an unknown one that this run can't
            settle yet (it was sent after the run started, or this is a
            preview), counted `airtable_writes_unknown`. Not asked again
          - a row of either scope table has its name: the normal matching's
            items (type mismatch, name taken, …) are about it already
          - a program while the sink does not create programs: not listed,
            only counted (`hub_programs_create_off`)

        An `unknown` marker sent BEFORE this run started, on a scope the
        matching above did not link: the row is not there. It is ended in
        the step's last commit (`_apply_unknown`) and the scope is asked
        about again here, never sent by the run. Unless a row with the SENT
        name is in this run's table and linked to no scope
        (`_sent_row_is_here`): the row may exist, so the marker keeps
        waiting (counted, nothing asked, nothing sent) until the matching's
        own item about that row is answered.

        Holds nothing. Keep in Hub only is remembered by the fingerprint
        (scope id + name: a Hub rename asks again, owner 2026-11-22). An
        Accept Hub is never "remembered": while its marker waits the `hub:`
        record stops the item; once the scope was linked and then kept
        Hub-only after "Deleted from Airtable", it is asked about again
        (`accept_hub_spent`), never re-created by a run.

        2W-9A (§5.17): one that is automatic (`_automatic_scopes`, no earlier
        answer, no refused write) is handed to `send_additions` instead. D23:
        a SIMULATED entry whose switch is on now is asked about again; the
        entry stays, so it is never sent by a run."""
        two_way = self.ctx.sync_mode == TWO_WAY
        origin = self.ctx.scope_origin.get(self.type)
        automatic = self._automatic_scopes()
        started_at = None if self.ctx.dry_run else self._run_started_at()
        for hs in list(self.index.scopes):
            if hs.id is None or hs.reserved or hs.type != self.type:
                continue
            rid = hub_key(hs.id)
            self.book.evaluate(rid, (HUB_ADDED,))
            if hs.record_id:
                continue  # linked (meanwhile, or by this run): an open item of it closes
            entry = self._marker(hs.id)
            if (
                entry is not None
                and sent_markers.is_unknown(entry)
                and sent_markers.sent_before(entry, started_at)
                and not self._sent_row_is_here(entry)
            ):
                # This run's read could have shown the row, and no row
                # linked the scope: not created. Asked about again below.
                self.not_created[hs.id] = entry.get("at")
                self.sent_once.add(hs.id)
                entry = None
            reopened = entry is not None and self._reopened(entry)
            if entry is not None and not reopened:
                self._count_pending(hs.id, hs.name, entry)
                continue
            if not two_way or name_key(hs.name) in table_names:
                continue
            if self.type == "program" and origin is None:
                self.counts["hub_programs_create_off"] += 1
                continue
            inputs = {"scope_id": hs.id, "name": hs.name}
            payload = {
                "scope_id": hs.id,
                "hub": hs.name,
                "type": self.type,
                "airtable_table": self.table,
                "origin": origin,  # what a create writes to Origin, or None
                "choices": ["accept_hub", "keep_hub"],
            }

            def ask(payload: dict, *, rid: str = rid, scope_id: int = hs.id, name: str = hs.name, inputs: dict = inputs) -> str:
                outcome = self.book.raise_item(
                    rid, HUB_ADDED, inputs=inputs, subject=name, hub_id=scope_id, payload=payload, spent=(ACCEPT_HUB,)
                )
                if self.book.last_spent is not None:
                    self.log("accept_hub_spent", airtable_record_id=rid, hub_id=scope_id, subject=name, old_value=self.book.last_spent[0])
                if outcome != "remembered":
                    self.counts["hub_added"] += 1
                return outcome

            if (
                not reopened
                and hs.id in automatic
                and hs.id not in self.sent_once  # sent once without getting linked: a decision now
                and not self.book.ever_answered(rid, HUB_ADDED)
            ):
                refused = self.additions.refusal(self.book, rid, HUB_ADDED, inputs)
                if refused is None:
                    self._queue_scope(hs, rid, automatic[hs.id], payload, ask)
                    continue
                payload["refused"] = refused
            if ask(payload) == "opened" and reopened:
                self._log_reopened(rid, hs.id, hs.name, ROW)
        self.commit()

    # ── 2-way: additions the run sends itself (§5.17, 2W-9A) ────────────

    def _automatic_scopes(self) -> dict[int, datetime]:
        """The scopes of this step's type a run may send by itself, with
        their age: made in the Hub (Origin "Hub": one the sync made is
        Airtable's) after 2-way was switched on, and never kept as Hub-only
        after "Deleted from Airtable"."""
        if self.additions is None or self.additions.since is None:
            return {}
        from app.services.airtable_sync.additions import kept_scopes

        kept = kept_scopes(self.db)
        return {
            sid: created_at
            for sid, created_at in self.db.query(ScopeV2.id, ScopeV2.created_at).filter(
                ScopeV2.type == self.type, ScopeV2.airtable_record_id.is_(None), ScopeV2.origin == ORIGIN_HUB
            )
            if sid not in kept and self.additions.is_new(created_at)
        }

    def _queue_scope(self, hs: HubScope, rid: str, created_at: datetime, payload: dict, ask: Callable[[dict], Any]) -> None:
        from app.services.airtable_sync import two_way
        from app.services.airtable_sync.additions import Addition

        scope_id, name = hs.id, hs.name

        def send(get_writer, log, actor) -> dict:
            return two_way.send_scope_added(
                self.db, entity=self.entity, scope_id=scope_id, shown_name=name, key=rid, subject=name,
                get_writer=get_writer, log=log, actor=actor,
            )

        self.to_send.append(
            Addition(
                table="clusters" if self.type == "cluster" else "programs", created_at=created_at, order=scope_id,
                entity=self.entity, rid=rid, kind=HUB_ADDED, field="", subject=name, hub_id=scope_id,
                payload=payload, send=send, ask=ask,
            )
        )

    def send_additions(self) -> None:
        """The step's last part, after its normal work is committed."""
        if self.additions is not None and self.to_send:
            self.additions.send_all(self, self.to_send)

    # ── deleted from Airtable (S4) ──────────────────────────────────────

    def belongs(self, hs: HubScope) -> bool:
        if hs.type is not None:
            return hs.type == self.type
        record = self.records.get(hs.record_id)
        return record is not None and record.hub_id == hs.id

    def detect_deleted(self, seen: set[str], *, item_kinds_for_gone: Iterable[str]) -> None:
        """Every linked scope of this step's type whose Record ID is not in
        Airtable any more → `scope_deleted`. Open items of records that are
        gone and own no scope are checked (and so closed) too."""
        deleted: set[str] = set()
        for hs in list(self.index.scopes):
            rid = hs.record_id
            if not rid or rid in seen or hs.id is None or not self.belongs(hs):
                continue
            deleted.add(rid)
            self.book.evaluate(rid, SCOPE_KINDS)
            self.book.raise_item(
                rid,
                "scope_deleted",
                inputs="deleted",
                subject=hs.name,
                hub_id=hs.id,
                payload=self._usage(hs),
            )
            self.counts["deleted"] += 1
        for rid in self.book.open_record_ids() - seen - deleted:
            self.book.evaluate(rid, item_kinds_for_gone)
        self.commit()

    def _usage(self, hs: HubScope) -> dict:
        db = self.db
        people = (
            db.query(UserV2.id, UserV2.name, UserV2.work_email, UserV2.is_deleted, RoleV2.name)
            .join(RoleAssignmentV2, RoleAssignmentV2.user_id == UserV2.id)
            .join(RoleV2, RoleV2.id == RoleAssignmentV2.role_id)
            .filter(RoleAssignmentV2.scope_id == hs.id)
            .order_by(UserV2.name, UserV2.id)
            .all()
        )
        grants = db.query(func.count(ResourceGrantV2.id)).filter(ResourceGrantV2.scope_id == hs.id).scalar()
        unused = not people and not grants
        return {
            "scope": _describe(hs),
            "airtable_table": self.table,
            "assignment_count": len(people),
            "resource_grant_count": grants,
            "people": [
                {"user_id": uid, "name": n, "email": e, "is_deleted": bool(d), "role": role}
                for uid, n, e, d, role in people[:PEOPLE_LISTED]
            ],
            "people_truncated": len(people) > PEOPLE_LISTED,
            # Delete only when nothing uses it (v1 §5.2); the delete itself
            # still goes through rbac_service.delete_scope, which refuses too.
            "choices": (["delete_scope"] if unused else []) + ["keep_hub_only"],
        }

    def summary(self) -> dict:
        finished = self.book.finish()
        # Last, in the step's last commit: a step that failed before this
        # line leaves every `unknown` marker as it was.
        self._apply_unknown()
        out = dict(self.counts)
        out.update(finished)
        self.commit()
        return dict(sorted(out.items()))


def _names(*tables: Iterable[SnapshotRecord]) -> set[str]:
    """Every name in these tables of the snapshot (rows with no Record ID
    too). `hub_added` gets both scope tables: a name on a row of the OTHER
    table already has its item (`scope_type_mismatch`, A-2's
    `scope_name_taken`), and Accept Hub could only be refused there
    (`name_in_use_in_airtable`)."""
    return {name_key(r.fields["name"]) for records in tables for r in records if r.fields.get("name")}


def _valid(step: _ScopeStep, rec: SnapshotRecord, seen: set[str]) -> tuple[str, str] | None:
    """(record id, name), or None after logging why the record is skipped.
    A skipped record with a Record ID still counts as seen (not deleted)."""
    rid, name = rec.record_id, rec.fields.get("name")
    if not rid:
        step.counts["skipped"] += 1
        step.log("skipped_no_record_id", subject=name, new_value=rec.api_id)
        return None
    if rid in seen:
        step.counts["skipped"] += 1
        step.log("skipped_duplicate_record_id", airtable_record_id=rid, subject=name, new_value=rec.api_id)
        return None
    seen.add(rid)
    if not name:
        step.counts["skipped"] += 1
        step.log("skipped_no_name", airtable_record_id=rid, new_value=rec.api_id)
        return None
    return rid, name


# ---------------------------------------------------------
# Clusters (C1)
# ---------------------------------------------------------


def clusters_step(ctx: RunContext) -> dict:
    step = _ScopeStep(ctx, entity="cluster", scope_type="cluster", table="Cluster", created_action="cluster_created")
    seen: set[str] = set()
    for rec in ctx.snapshot.clusters:
        step.counts["records"] += 1
        valid = _valid(step, rec, seen)
        if valid is not None:
            step.sync_scope(rec, *valid)
    step.commit()
    step.detect_deleted(seen, item_kinds_for_gone=SCOPE_KINDS)
    step.hub_added(_names(ctx.snapshot.clusters, ctx.snapshot.programs))
    step.send_additions()
    if ctx.dry_run:
        ctx.state[VIRTUAL_SCOPES] = [replace(hs) for hs in step.index.scopes if hs.virtual]
    return step.summary()


# ---------------------------------------------------------
# Programs (S1–S6, C2, C3)
# ---------------------------------------------------------


class _ProgramsStep(_ScopeStep):
    def __init__(self, ctx: RunContext) -> None:
        super().__init__(ctx, entity="program", scope_type="program", table="Public incl. Finance Dashboard", created_action="scope_created")
        # The cluster lookups come from the SNAPSHOT, not from Hub scopes, so
        # a Programs-only run still knows every cluster (R2, trap 5).
        self.clusters: dict[str, SnapshotRecord] = {}
        self.cluster_by_api: dict[str, str] = {}
        names: dict[str, list[str]] = {}
        for c in ctx.snapshot.clusters:
            if not c.record_id:
                continue
            self.clusters.setdefault(c.record_id, c)
            self.cluster_by_api[c.api_id] = c.record_id
            if c.fields.get("name"):
                names.setdefault(name_key(c.fields["name"]), []).append(c.record_id)
        self.cluster_names = names
        # A-2: a program may never take a cluster's name.
        self.reserved_names = {k: rids[0] for k, rids in names.items()}
        self.alias_clusters: dict[str, str] = {}  # → ctx.state[PROGRAM_ALIASES]

    def cluster_name(self, crid: str) -> str | None:
        c = self.clusters.get(crid)
        return c.fields.get("name") if c else None

    def run(self) -> dict:
        seen: set[str] = set()
        aliases: set[str] = set()
        for rec in self.ctx.snapshot.programs:
            self.counts["records"] += 1
            valid = _valid(self, rec, seen)
            if valid is None:
                continue
            rid, name = valid
            air = list(rec.fields.get("cluster_record_ids") or [])
            if "cluster_links" in rec.fields:
                # Not read through the middleware when it came back empty
                # for every program (plan §3.2, R3): nothing to compare.
                self._mismatch(rid, name, rec, air)
            # A row the Hub created is a program, never a C2 alias.
            same_named = [] if self._hub_made_program(rid, name) else self.cluster_names.get(name_key(name), [])
            if not air and len(same_named) == 1:
                aliases.add(rid)
                self.alias_clusters[rid] = same_named[0]
                self._alias(rec, rid, name, same_named[0])
                continue
            remembered = self._remembered_alias(rid) if not air and not same_named else None
            if remembered is not None:
                aliases.add(rid)
                self.alias_clusters[rid] = remembered
                self._alias(rec, rid, name, remembered, remembered=True)
                continue
            if air and same_named and rid not in self.index.by_record_id:
                # A-2: named like a cluster but not the cluster itself.
                self.book.evaluate(rid, SCOPE_KINDS)
                self.name_taken(rid, name, {"kind": "cluster", "cluster_record_id": same_named[0]}, reason="cluster_name")
                self.save_record(rid, rec, hub_id=None)
                self.commit()
                continue
            hs = self.sync_scope(rec, rid, name)
            if hs is not None:
                self._edges(rec, rid, name, hs, air)
        self.commit()
        self._count_unlinked_program_edges()
        # A program row that became a cluster alias no longer owns a program
        # scope: if one is still linked to its Record ID, that's S4 too.
        self.detect_deleted(seen - aliases, item_kinds_for_gone=SCOPE_KINDS + EDGE_KINDS)
        self.hub_added(_names(self.ctx.snapshot.programs, self.ctx.snapshot.clusters))
        self.send_additions()
        self.ctx.state[PROGRAM_ALIASES] = dict(self.alias_clusters)
        if self.ctx.dry_run:
            self.ctx.state[VIRTUAL_SCOPES] = [replace(hs) for hs in self.index.scopes if hs.virtual]
        return self.summary()

    def _hub_made_program(self, rid: str, name: str) -> bool:
        """Whether this Programs row is (or may be) one the Hub created, so
        it is a program whatever it is named like. Only from what a Hub
        create really leaves, never from the scope's Origin (a hand-made
        scope a row was linked to by name has Origin "Hub" too, and is
        compared as any other row, as in 1-way):
          - its Record ID is linked to a Program scope whose sync record
            says the Hub created the row (`HUB_CREATED` in its base, put
            there by the create that linked it)
          - an unlinked Program scope has an `unknown` marker for this very
            name: this row may be the one that create made, and the name
            matching that follows links it"""
        hs = self.index.by_record_id.get(rid)
        if hs is not None:
            record = self.records.get(rid)
            base = record.base if record is not None and record.hub_id == hs.id else None
            return hs.type == "program" and isinstance(base, dict) and bool(base.get(HUB_CREATED))
        for sid in self.sent_names.get(name_key(name), ()):
            waiting = self.index.by_id.get(sid)
            if waiting is not None and waiting.record_id is None and waiting.type == "program":
                return True
        return False

    def _count_unlinked_program_edges(self) -> None:
        """Hand-made edges into a program not linked to Airtable yet (a
        Hub-made program, §5.6.3): counted, never listed; they are sent once
        both scopes are linked (§5.6.4)."""
        ids = [hs.id for hs in self.index.scopes if hs.id is not None and hs.type == "program" and not hs.record_id]
        if not ids:
            return
        n = (
            self.db.query(func.count(ScopeEdgeV2.id))
            .filter(ScopeEdgeV2.child_scope_id.in_(ids), ScopeEdgeV2.source != SYNC_EDGE)
            .scalar()
        )
        if n:
            self.counts["cluster_edges_not_listed"] += n

    # ── C2 ──────────────────────────────────────────────────────────────

    def _remembered_alias(self, rid: str) -> str | None:
        """The cluster this row was the alias of, when its record says so and
        that cluster is still in Airtable (the names may differ now: a rename
        that reached one row only)."""
        record = self.records.get(rid)
        base = record.base if record is not None else None
        if not isinstance(base, dict) or not base.get("is_cluster"):
            return None
        crid = base.get("cluster_record_id")
        return crid if crid in self.clusters else None

    def _alias(self, rec: SnapshotRecord, rid: str, name: str, cluster_rid: str, *, remembered: bool = False) -> None:
        """The row IS the cluster: no scope of its own, a `program` record
        pointing at the cluster's scope (Program Roles on it land there)."""
        self.book.evaluate(rid, SCOPE_KINDS + EDGE_KINDS)
        cluster = self.index.by_record_id.get(cluster_rid)
        hub_id = cluster.id if cluster is not None else None
        self.counts["aliases"] += 1
        self.log("program_is_cluster", airtable_record_id=rid, hub_id=hub_id, subject=name, new_value=cluster_rid)
        if remembered:
            self.counts["aliases_remembered"] += 1
            self.log("alias_name_differs", airtable_record_id=rid, hub_id=hub_id, subject=name, field="name", old_value=self.cluster_name(cluster_rid), new_value=name)
        if cluster is None:
            self.counts["waiting"] += 1
            self.log("scope_not_synced", airtable_record_id=rid, subject=name, field="cluster", new_value=cluster_rid)
        else:
            self._alias_name(rid, name, cluster, cluster_rid)
        self.save_record(rid, rec, hub_id=hub_id, base={"name": name, "is_cluster": True, "cluster_record_id": cluster_rid})
        self.commit()

    def _alias_name(self, rid: str, name: str, cluster: HubScope, cluster_rid: str) -> None:
        """The alias row's name against the cluster's Hub name (2-way plan
        §5.6.1). While the cluster's own row still differs from the Hub, the
        cluster's item covers both rows; once it agrees, a differing alias
        row is a Hub-only change of its own (a rename that reached only the
        cluster row)."""
        sent = self._name_sent(rid, cluster, name)
        if name_key(name) == name_key(cluster.name):
            return
        cluster_name = self.cluster_name(cluster_rid)
        if cluster_name is None or name_key(cluster_name) != name_key(cluster.name):
            return
        self._hub_changed(rid, cluster, name, name, sent, alias_of=cluster_rid)

    # ── D-6: text vs link ───────────────────────────────────────────────

    def _mismatch(self, rid: str, name: str | None, rec: SnapshotRecord, air: list[str]) -> None:
        """The text is what counts; the link disagreeing is only logged.
        The link holds Cluster API ids: mapped through the snapshot to
        "Record Id" values before comparing."""
        linked = [self.cluster_by_api.get(api, f"unknown link {api}") for api in rec.fields.get("cluster_links") or []]
        if set(linked) != set(air):
            self.counts["cluster_mismatches"] += 1
            self.log("cluster_mismatch", airtable_record_id=rid, subject=name, field="cluster", old_value=linked, new_value=air)

    # ── C3: the parent set, three-way ───────────────────────────────────

    def _edges(self, rec: SnapshotRecord, rid: str, name: str, hs: HubScope, air: list[str]) -> None:
        """Airtable (the text set) vs base (`base.clusters`, the last agreed
        set) vs Hub (this program's `airtable_sync` edges), per cluster:

          Airtable adds          → add the edge (`edge_added`); a hand-made
                                   edge already there counts as present and
                                   STAYS manual (`edge_is_manual`)
          Airtable drops, sync
          edge still there       → `cluster_edge_removed` item (field = the
                                   cluster); the edge stays, base keeps it
          Hub dropped it only    → `hub_differs`, nothing re-added; in 2-way
                                   also `cluster_edge_hub_removed`
          Hub-made (manual) edge
          Airtable doesn't list  → 2-way: `cluster_edge_hub_added` (a linked
                                   cluster only); otherwise nothing
          cluster scope missing  → waits (`scope_not_synced`), retried next run
        An id matching no cluster → `unknown_cluster`, which holds every edge
        of this program (its other items are carried, not re-checked).

        2-way (plan §5.6.4, 2W-6): the two `_hub_` kinds hold nothing; field
        = the cluster's Record Id; Accept Hub first + Keep in Hub only. Only
        a cluster → program edge between two LINKED scopes is listed; a
        manual edge from anything else (a plain Scope, Hub / All Scopes, a
        program, an unlinked cluster) is counted (`cluster_edges_not_listed`).
        Rule 2 (`hub_sent["cluster:<id>"]`, `_link_sent`): a sent add / remove
        is confirmed once "Cluster Record Id" shows it, pending (counted, not
        re-asked) while the Hub still holds it, dropped once the Hub changed
        again; a `kept` entry (Keep on `cluster_edge_removed` in 2-way) stops
        `cluster_edge_hub_added` for that same decision. A remembered Accept
        Hub is never repeated (`spent`: the item opens again, no Airtable
        call). 2W-9A (§5.17): a NEW hand-made link is handed to
        `send_additions`; a removal or a put-back never is."""
        book = self.book
        book.evaluate(rid, ("unknown_cluster",))
        unknown = [c for c in air if c not in self.clusters]
        if unknown:
            self.counts["held"] += 1
            book.raise_item(
                rid,
                "unknown_cluster",
                inputs=sorted(unknown),
                subject=name,
                hub_id=hs.id,
                payload={"unknown_cluster_record_ids": unknown, "cluster_record_ids": air},
            )
            self.commit()
            return
        book.evaluate(rid, LINK_KINDS)
        two_way = self.ctx.sync_mode == TWO_WAY

        base = self.base_of(rid, hs)
        agreed = base.get("clusters") if base else None
        # parent scope id → edge id
        sync_parents: dict[int, int] = {}
        manual_parents: dict[int, int] = {}
        made: dict[int, datetime | None] = {}  # edge id → created_at (2W-9A)
        if hs.id is not None:
            for edge_id, parent_id, source, created_at in self.db.query(
                ScopeEdgeV2.id, ScopeEdgeV2.parent_scope_id, ScopeEdgeV2.source, ScopeEdgeV2.created_at
            ).filter(ScopeEdgeV2.child_scope_id == hs.id):
                made[edge_id] = created_at
                (sync_parents if source == SYNC_EDGE else manual_parents)[parent_id] = edge_id

        def rids_of(parent_ids: dict[int, int]) -> dict[str, int]:
            # Only edges to a scope still linked to a cluster take part; a
            # sync edge to anything else is left alone. Record Id → edge id.
            out: dict[str, int] = {}
            for pid, edge_id in parent_ids.items():
                p = self.index.by_id.get(pid)
                if p is not None and p.record_id and p.type in (None, "cluster"):
                    out[p.record_id] = edge_id
            return out

        h_map, m_map = rids_of(sync_parents), rids_of(manual_parents)

        def listable(crid: str) -> bool:
            # Only a cluster → program edge between two LINKED scopes is an
            # item (§5.6.4): the parent a linked Cluster scope that Airtable's
            # Cluster table has. The program is linked (it has this record).
            p = self.index.by_record_id.get(crid)
            return p is not None and p.type == "cluster" and crid in self.clusters

        # Hand-made edges Airtable has nowhere to hold: counted, never listed.
        not_listed = len(manual_parents) - sum(1 for c in m_map if listable(c))
        if not_listed:
            self.counts["cluster_edges_not_listed"] += not_listed

        record = self.records.get(rid)
        if record is not None and record.hub_id != hs.id:
            record = None
        entries = link_entries(record.hub_sent if record is not None else None)
        before_entries = {k: dict(v) for k, v in entries.items()}
        # 2W-9A: hand-made edges Airtable once listed and then dropped.
        marks = {k: v for k, v in ((record.hub_sent or {}) if record is not None else {}).items() if k.startswith(DROPPED_PREFIX)}
        dropped = {c: marks[DROPPED_PREFIX + c] for c in (k[len(DROPPED_PREFIX):] for k in marks)}
        dropped = {c: m for c, m in dropped.items() if c in m_map and m == edge_mark(m_map[c], made[m_map[c]])}
        reopened: set[str] = set()

        a_set, b_set = set(air), set(agreed or [])
        h_set, m_set = set(h_map), set(m_map)
        new_base: set[str] = set()
        removed: list[str] = []
        hub_added: list[str] = []
        hub_removed: list[str] = []
        for crid in sorted(a_set | b_set | h_set | m_set | set(entries)):
            in_a, in_b, in_h, in_m = crid in a_set, crid in b_set, crid in h_set, crid in m_set
            in_hub = in_h or in_m
            cname = self.cluster_name(crid)
            edge_log = {"airtable_record_id": rid, "hub_id": hs.id, "subject": name, "field": "cluster"}
            state = self._link_sent(crid, cname, entries, in_a=in_a, in_hub=in_hub, log=edge_log)
            if state == "reopened":
                reopened.add(crid)
            if in_a:
                dropped.pop(crid, None)
            elif two_way and in_m and in_b and not in_h:
                dropped[crid] = edge_mark(m_map[crid], made[m_map[crid]])
            if state == "contradicted":
                # A written change Airtable undid: the entry is gone. A
                # hand-made link Airtable took off again is asked about,
                # never sent by a run (as one Airtable dropped).
                if in_m and not in_a:
                    dropped[crid] = edge_mark(m_map[crid], made[m_map[crid]])
                state = None
            if not in_a:
                if in_h:
                    if in_b:
                        new_base.add(crid)  # still agreed until an admin answers
                    if state != "pending":  # pending: an Accept Hub put it back
                        removed.append(crid)
                elif in_m and state in (None, "reopened") and two_way and listable(crid):
                    hub_added.append(crid)
                # else Airtable dropped it and the Hub has no sync edge: agreed.
                continue
            if in_hub:
                new_base.add(crid)
                if in_m and not in_h and not in_b:
                    self.log("edge_is_manual", **edge_log, new_value={"cluster": crid, "name": cname})
                continue
            if in_b:
                # Airtable unchanged, an admin removed the edge: keep the Hub.
                new_base.add(crid)
                if state == "pending":  # the removal is on its way (Rule 2)
                    continue
                self.counts["hub_differs"] += 1
                self.log("hub_differs", **edge_log, old_value={"cluster": crid, "name": cname}, new_value=None)
                if two_way and listable(crid):
                    hub_removed.append(crid)
                continue
            if state == "pending":
                # A removal the Hub sent that Airtable still shows: never
                # re-added; Airtable's set stays the agreed one.
                new_base.add(crid)
                continue
            if state == "reopened":  # the same, simulated: its item comes back (D23)
                new_base.add(crid)
                if listable(crid):
                    hub_removed.append(crid)
                continue
            parent = self.index.by_record_id.get(crid)
            if parent is None or parent.type == "program":
                self.counts["waiting"] += 1
                self.log("scope_not_synced", **edge_log, new_value={"cluster": crid, "name": cname})
                continue
            if not self.ctx.dry_run:
                try:
                    create_scope_edge(self.db, parent.id, hs.id, source=SYNC_EDGE)
                except RbacGraphError as exc:
                    self.refused(exc, "edge_refused", **edge_log)
                    continue
            new_base.add(crid)
            self.counts["edges_added"] += 1
            self.log("edge_added", **edge_log, new_value={"cluster": crid, "name": cname})
            self.commit()

        live = self.additions is not None and self.additions.live("scopes")

        def link_payload(crid: str, choices: list[str], **change: str) -> dict:
            parent = self.index.by_record_id.get(crid)
            would_send = full_link_list(air, real_link_entries(entries) if live else entries, **change)
            names = {c: self._cluster_label(c) for c in dict.fromkeys([*air, *would_send, crid])}
            return {
                "program_scope_id": hs.id,
                "program_name": name,
                "cluster_record_id": crid,
                "cluster_scope_id": parent.id if parent else None,
                "cluster_name": parent.name if parent else self.cluster_name(crid),
                "cluster_record_ids": air,  # what the click's stale check compares
                # What Accept Hub would write now (the full list, D27) and
                # every listed cluster's name, for the confirmation.
                "would_send": would_send,
                "cluster_names": names,
                "choices": choices,
            }

        def raise_link(kind: str, crid: str, inputs: Any, payload: dict, count: str | None) -> None:
            outcome = book.raise_item(
                rid, kind, field=crid, inputs=inputs, subject=name, hub_id=hs.id, payload=payload, spent=(ACCEPT_HUB,)
            )
            if book.last_spent is not None:
                # A remembered Accept Hub, explicitly (§5.4): never repeated
                # by a run (no Airtable call); the item asks again.
                self.log("accept_hub_spent", airtable_record_id=rid, hub_id=hs.id, subject=name, field="cluster", old_value=crid)
            if count is not None and outcome != "remembered":
                self.counts[count] += 1
            if crid in reopened and outcome == "opened":
                self._log_reopened(rid, hs.id, name, "cluster")

        for crid in removed:
            self.counts["edge_removals"] += 1
            raise_link(EDGE_REMOVED, crid, crid, link_payload(crid, ["remove_edge", "keep"], add=crid), None)
        for crid in hub_added:
            # Keep in Hub only remembered by the pair (owner 2026-11-23) and
            # the Hub edge: a link removed and made again asks again.
            inputs = {"cluster": crid, "edge": m_map.get(crid)}
            payload = link_payload(crid, ["accept_hub", "keep_hub"], add=crid)

            def ask(payload: dict, *, crid: str = crid, inputs: dict = inputs) -> None:
                raise_link(HUB_EDGE_ADDED, crid, inputs, payload, "hub_edges_added")

            # 2W-9A (§5.17): made after 2-way was switched on, and nothing was
            # ever decided about it, by an admin or by Airtable.
            created_at = made.get(m_map.get(crid))
            if (
                self.additions is not None
                and crid not in reopened
                and crid not in dropped
                and self.additions.is_new(created_at)
                and not book.ever_answered(rid, HUB_EDGE_ADDED, crid)
                and not book.ever_answered(rid, EDGE_REMOVED, crid)
            ):
                refused = self.additions.refusal(book, rid, HUB_EDGE_ADDED, inputs, crid)
                if refused is None:
                    self._queue_link(hs, rid, name, crid, created_at, m_map[crid], air, payload, ask)
                    continue
                payload["refused"] = refused
            ask(payload)
        for crid in hub_removed:
            raise_link(HUB_EDGE_REMOVED, crid, {"cluster": crid}, link_payload(crid, ["accept_hub", "keep_hub"], remove=crid), "hub_edges_removed")

        if not self.ctx.dry_run and record is not None:
            record.base = {**(record.base or {}), "clusters": sorted(new_base)}
            now_marks = {DROPPED_PREFIX + c: m for c, m in dropped.items()}
            if entries != before_entries or now_marks != marks:
                # Every other key (the name's entry, old data: an old link
                # entry too) is kept as it is.
                kept = {
                    k: v
                    for k, v in (record.hub_sent or {}).items()
                    if not k.startswith((LINK_PREFIX, DROPPED_PREFIX)) or sent_markers.is_old_link_entry(v)
                }
                kept.update({link_key(c): e for c, e in entries.items()})
                kept.update(now_marks)
                record.hub_sent = kept or None
        self.commit()

    def _queue_link(
        self, hs: HubScope, rid: str, name: str, crid: str, created_at: datetime, edge_id: int, air: list[str], payload: dict, ask: Callable[[dict], Any]
    ) -> None:
        from app.services.airtable_sync import two_way
        from app.services.airtable_sync.additions import Addition

        program_id, shown = hs.id, list(air)

        def send(get_writer, log, actor) -> dict:
            return two_way.send_cluster_link(
                self.db, kind=HUB_EDGE_ADDED, rid=rid, crid=crid, program_id=program_id, shown_clusters=shown,
                subject=name, get_writer=get_writer, log=log, actor=actor,
            )

        self.to_send.append(
            Addition(
                table="programs", created_at=created_at, order=edge_id, entity=self.entity, rid=rid, kind=HUB_EDGE_ADDED,
                field=crid, subject=name, hub_id=program_id, payload=payload, send=send, ask=ask,
            )
        )

    def _cluster_label(self, crid: str) -> str | None:
        p = self.index.by_record_id.get(crid)
        return p.name if p is not None else self.cluster_name(crid)

    def _link_sent(self, crid: str, cname: str | None, entries: dict[str, dict], *, in_a: bool, in_hub: bool, log: dict) -> str | None:
        """Rule 2 for one cluster link (§5.3): what an Accept Hub sent
        (or a Keep kept), against this run's "Cluster Record Id" and the
        Hub's edges. Returns "pending" (sent, the Hub still holds it,
        Airtable doesn't show it yet), "kept", "contradicted" or None.
        Confirmed and superseded entries leave `entries` (saved by the
        caller; a preview saves nothing). Never calls Airtable.

        "contradicted": a WRITTEN change is in Airtable from the moment it
        is sent, so one sent before this run started that this run's read
        does not show was changed in Airtable since. It is over
        (`airtable_write_superseded`), never pending. A simulated entry was
        never sent and stays pending as before."""
        entry = entries.get(crid)
        if entry is None:
            return None
        op = entry.get("op")
        value = {"cluster": crid, "name": cname, "op": op}
        if entry.get("kept"):
            if in_hub and not in_a:
                self.counts["links_kept"] += 1
                return "kept"
            if not in_hub:
                self.log("hub_kept_superseded", **log, old_value=value)
            del entries[crid]
            return None
        wanted = in_a if op == ADD else not in_a  # Airtable shows the change
        hub_holds = in_hub if op == ADD else not in_hub  # the Hub still wants it
        if wanted:
            self.counts["airtable_writes_confirmed"] += 1
            self.log("airtable_write_confirmed", **log, old_value=entry.get("list"), new_value=value)
        elif hub_holds and self._reopened(entry):  # D23: its item comes back, the entry stays
            return "reopened"
        elif hub_holds and not entry.get("simulated") and sent_markers.sent_before(entry, self._started()):
            self.log("airtable_write_superseded", **log, old_value=value, new_value={"changed_in": "airtable"})
            del entries[crid]
            return "contradicted"
        elif hub_holds:
            self.counts["airtable_writes_pending"] += 1
            self.log("airtable_write_pending", **log, old_value=entry.get("list"), new_value=value)
            return "pending"
        else:
            self.log("airtable_write_superseded", **log, old_value=value, new_value=None)
        del entries[crid]
        return None


def programs_step(ctx: RunContext) -> dict:
    return _ProgramsStep(ctx).run()
