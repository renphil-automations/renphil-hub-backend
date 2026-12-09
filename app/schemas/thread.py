"""Pydantic request/response models for the Thread widget
(plan_thread_widget_2026-08-17.md) — Phase 1 (threads/comments/votes) +
Phase 3 (mentions) + Phase 4 (notifications).

`mentions` now appears on the create/update request models (a
`list[MentionInput]`) and on `ThreadSummary`/`CommentSummary` (a
`list[MentionEntry]`, inherited by `ThreadDetail`). The request shape mirrors
the stored/response shape (`{email, name, token}`, plan D13) rather than a
bare email list, because the composer's own mention-tracking state is
already `{token -> email, name}` (plan §5.4) and serializes directly into
this array — but `name`/`token` on the way IN are never trusted (plan §5.3):
`thread_service._validate_and_resolve_mentions` re-derives both from the
`users` row it matches on `email` and discards whatever the client sent.

`NotificationEntry` / `NotificationListResponse` / `UnreadCountResponse`
(bottom of this file) back `GET /notifications`, `GET
/notifications/unread-count`, `POST /notifications/{id}/read` and `POST
/notifications/read-all` (plan §4.1, §4.5, §7).

`ThreadStatus` / `ThreadModerationRow` / `ThreadModerationListResponse` /
`ThreadModerationSummary` are phase 2a
(`plan_thread_moderation_2026-09-18.md` §4.3) — the moderation queue and
history list the "Threads Management" page (built in phase 2c) consumes.
`ThreadSummary.status` is now the typed `ThreadStatus` rather than a bare
`str`, and gained `reviewed_by_email`/`reviewed_by_name`/`reviewed_at`,
inherited by `ThreadDetail` and `ThreadModerationRow` alike.

`ThreadRevisionStatus` / `ThreadRevisionSummary` / `ThreadRevisionDetail` /
`RevisionDecisionRequest` / `ThreadUpdateResult` are thread versioning
(`plan_thread_edit_versioning_2026-09-22.md` §3, phase A, with the
2026-09-23 amendments): every published version of a thread is a
revision row. PATCH now returns `ThreadUpdateResult`, not `ThreadDetail`;
`ThreadSummary.pending_revision_count` and `ThreadDetail.pending_revisions`
are the same feature. `ThreadRevisionModerationRow` /
`ThreadRevisionModerationListResponse` / `ThreadRevisionHistoryFacets` /
`ThreadRevisionModerationSummary` back the separate Revision Management
section; Threads Management's own shapes are unchanged.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field, field_validator

# Unicode code points, not bytes and not UTF-16 code units — Python's
# `len()` on a `str` already counts code points, so no special handling is
# needed here (plan §4.2, finding E8). This is the whole reason code points
# were chosen as the shared unit: both Python and JS can compute them with
# no extra machinery, and they agree.
MAX_TITLE_LENGTH = 200
MAX_CONTENT_LENGTH = 5000

# plan §4.7 control (1) / §5.3 item 3 — counts SURVIVING (validated)
# mentions, not the raw claimed count. Over the cap is a 400 naming the
# limit, never a silent truncation.
MAX_MENTIONS_PER_POST = 25


class MentionInput(BaseModel):
    """One entry of a client-submitted `mentions` array (plan §5.3/§5.4).
    Only `email` is ever trusted — it's the key the server looks up in
    `users` — `name`/`token` are accepted so the wire shape matches what the
    composer already tracks, but the server overwrites both from the matched
    row before anything is stored (plan §5.3: "the server overwrites both
    from the users row it just matched, so a client cannot make a chip
    render someone else's name")."""

    email: str
    name: str | None = None
    token: str | None = None


class MentionEntry(BaseModel):
    """A validated, resolved mention (plan D13) — `email` is the only
    identity; `name` and `token` are display snapshots of how the mention
    read when it was posted (plan §3.6's "display snapshot is not an
    anchor"). Mirrors the JSONB shape stored in `threads.mentions` /
    `thread_comments.mentions`."""

    email: str
    name: str
    token: str


class MentionableUser(BaseModel):
    """One row of `GET /threads/component/{link}/mentionable-users` (plan
    §5.1; per-widget since plan_thread_moderation_2026-09-18.md M9)."""

    token: str
    name: str
    email: str
    headshot_url: str | None = None


def _validate_title(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("Title is required")
    if len(value) > MAX_TITLE_LENGTH:
        raise ValueError(f"Title must be at most {MAX_TITLE_LENGTH} characters")
    return value


def _validate_content(value: str) -> str:
    # Stored as raw markdown, untrimmed (plan §4.2 — "No sanitizing on
    # write"). The emptiness check still strips, purely to reject
    # whitespace-only posts; the stored value itself is `value` unchanged.
    if not value.strip():
        raise ValueError("Content is required")
    if len(value) > MAX_CONTENT_LENGTH:
        raise ValueError(f"Content must be at most {MAX_CONTENT_LENGTH} characters")
    return value


class ThreadCreateRequest(BaseModel):
    title: str
    content: str
    mentions: list[MentionInput] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        return _validate_title(value)

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        return _validate_content(value)


class ThreadUpdateRequest(BaseModel):
    """Fields optional — a PATCH may touch any subset independently.
    `mentions: None` (the default — omitted from the JSON body) means
    "leave the stored mentions alone"; an explicit array, even `[]`,
    means "replace them with this validated set" — the same tri-state
    convention `title`/`content` already use, extended to `mentions` so a
    PATCH that only touches the title can't silently wipe existing
    mentions by omission."""

    title: str | None = None
    content: str | None = None
    mentions: list[MentionInput] | None = None
    # plan_thread_edit_versioning amendment A2 (2026-09-23): an EDITOR's edit
    # of an approved thread goes live as an auto-approved revision, and is
    # refused with 409 `earlier_revisions_pending` while the thread has
    # pending author revisions — unless this is true, which marks those
    # revisions `overwritten`. The destructive path is opt-in on the wire,
    # the same rule as `RevisionDecisionRequest.overwrite`. Ignored on every
    # other path (a non-editor's edit is staged, never overwrites anything).
    overwrite: bool = False

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str | None) -> str | None:
        return _validate_title(value) if value is not None else None

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str | None) -> str | None:
        return _validate_content(value) if value is not None else None


class CommentCreateRequest(BaseModel):
    content: str
    mentions: list[MentionInput] = Field(default_factory=list)

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        return _validate_content(value)


class CommentUpdateRequest(BaseModel):
    """`mentions` follows the same None-means-don't-touch convention as
    `ThreadUpdateRequest` (see there). Plan §4.1's endpoint table doesn't
    list `mentions[]` in this one request's notes column, unlike every
    other create/update endpoint — treated as an incomplete table entry
    rather than a deliberate asymmetry (plan §12 item 2: "comments support
    markdown and mentions, same rules ... as threads"), flagged in the
    session handoff rather than silently resolved either way."""

    content: str | None = None
    mentions: list[MentionInput] | None = None

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str | None) -> str | None:
        return _validate_content(value) if value is not None else None


class VoteRequest(BaseModel):
    # 0 clears the caller's vote (plan §4.1).
    value: Literal[1, -1, 0]


# The status lifecycle (plan_thread_moderation_2026-09-18.md §2) — matches
# the database CHECK (ck_threads_status) exactly; no other value is ever
# written.
ThreadStatus = Literal["pending", "approved", "rejected"]


class ThreadSummary(BaseModel):
    """One row of the list endpoint (plan §4.1 — "counts + the caller's own
    vote per row")."""

    id: int
    component_id: int
    title: str
    author_email: str
    author_name: str | None
    status: ThreadStatus
    # Moderation decision (plan_thread_moderation_2026-09-18.md §3.1) — all
    # three NULL unless an editor has explicitly decided this thread (M5:
    # an editor's own auto-approved post is NOT "reviewed").
    reviewed_by_email: str | None = None
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None
    # Two counts, rendered separately — never collapsed into a net score
    # (D10, amended 2026-08-19). There is deliberately no `score` field: the
    # UI shows up and down as independent like/dislike controls, and a
    # derived total that nothing renders is a field a future implementer
    # renders by accident.
    up_count: int
    down_count: int
    comment_count: int
    created_at: datetime
    edited_at: datetime | None
    my_vote: Literal[1, -1, 0]
    # Resolved, validated entries (plan D13/§5.3) — the list view doesn't
    # render markdown bodies so it never needs these for the chip plugin,
    # but they ride along here (rather than only on ThreadDetail) so every
    # response shape that DOES render markdown (ThreadDetail, via
    # inheritance) gets them without a second field declaration.
    mentions: list[MentionEntry] = Field(default_factory=list)
    # Bounded preview for the list row's "read without opening the thread"
    # card (2026-08-20 UI pass) — deliberately NOT the full `content`
    # ThreadDetail carries: the list endpoint still never sends a page of
    # full markdown bodies (plan §4.1). Since 2026-10-06 it is
    # `thread_service.generate_preview_excerpt`: block syntax flattened but
    # INLINE markdown (links, emphasis, code) kept, so the card can render
    # links like the modal does. Revisions and notifications still use the
    # plain-text `generate_notification_excerpt`.
    content_excerpt: str = ""
    # plan_thread_reactions_list_and_card_body P1 — the widget card's
    # STRUCTURED preview (block markdown kept) and whether visible text was
    # dropped to make it. At most
    # `thread_service.CARD_PREVIEW_MAX_OUTPUT_CHARS` (1,500 + a closing fence,
    # 1,541) code points, built from the published body only. Filled on the
    # widget list and on ThreadDetail; moderation rows (Thread Review,
    # History, decide responses) leave them EMPTY ("" / False). The defaults
    # keep older response builders valid.
    content_preview: str = ""
    content_truncated: bool = False
    # plan_thread_edit_versioning_2026-09-22.md §3/§4.4 — how many staged
    # edits this thread has awaiting review, SCOPED server-side: non-zero
    # only for the thread's author or an editor of its widget (or any
    # ancestor); every other caller gets 0, so a plain viewer never learns
    # that someone is editing a thread. Drives the widget row's indicator.
    pending_revision_count: int = 0
    # plan_thread_reject_resubmit_2026-11-07.md §3 — "Revision N": how many
    # times the author resubmitted this thread after a decline (0 = the
    # original submission; owner decision 8).
    resubmission_count: int = 0
    # The latest submission instant: `created_at` until the first
    # resubmission, then that resubmission's instant. The Pending queue
    # orders by it (owner decision 14).
    submitted_at: datetime
    # plan_thread_pending_edit_update_2026-11-10 §3.8 (U9) — bumped by each
    # author edit of a PENDING thread that changes it. A reviewer echoes it
    # back as `expected_edit_count` (approve/reject); a mismatch is 409
    # `thread_changed`. Declared here so `ThreadDetail` and
    # `ThreadModerationRow` both carry it; meaningless once published.
    edit_count: int = 0


# The revision lifecycle (plan_thread_edit_versioning_2026-09-22.md §1.1) —
# its OWN four values, matching ck_thread_revisions_status, deliberately not
# a reuse of ThreadStatus.
ThreadRevisionStatus = Literal["pending", "approved", "rejected", "overwritten"]

# Where a revision came from (amendment A3, 2026-09-23) — matches
# ck_thread_revisions_origin. 'original' is the published v1 (written when
# the thread is PUBLISHED: at create for an editor's post, at approval for a
# viewer's); 'author' is a non-editor author's staged edit (the only origin
# that is ever `pending`); 'editor' is an editor-author's direct edit,
# auto-approved.
ThreadRevisionOrigin = Literal["original", "author", "editor"]


class ThreadRevisionSummary(BaseModel):
    """One version of a published thread (plan_thread_edit_versioning §3,
    amended 2026-09-23) — a COMPLETE snapshot's metadata plus an excerpt;
    the body is on `ThreadRevisionDetail`, the same Summary/Detail split
    the thread endpoints use.

    `reviewed_*` are set on EVERY non-pending row: the deciding editor for
    an author edit; on an `overwritten` row, the editor who displaced it;
    on an auto-approved row (`origin` 'original'/'editor'), whoever
    published it — the approving editor for a viewer's v1, the editor
    themselves for their own post or direct edit."""

    id: int
    thread_id: int
    version: int
    title: str
    status: ThreadRevisionStatus
    origin: ThreadRevisionOrigin
    submitted_by_email: str
    submitted_by_name: str | None
    submitted_at: datetime
    reviewed_by_email: str | None = None
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None
    # generate_notification_excerpt, as ThreadSummary.content_excerpt does.
    content_excerpt: str = ""
    # plan_thread_reject_resubmit_2026-11-07.md §3. The reviewer's reason
    # for a decline — None on every non-rejected row and on a decline made
    # before reasons existed (owner decision 12).
    rejection_reason: str | None = None
    # A rework of a declined edit (owner decision 9): the declined revision's
    # id and version ("Resubmission of v5"), and this row's "Revision N" in
    # the rework chain (the declined one's number + 1; 0 = not a rework).
    resubmission_of_id: int | None = None
    resubmission_of_version: int | None = None
    # 2026-11-09 relabel: the version of the chain's FIRST edit (the one no
    # rework points back from), so every attempt reads "v4 (Revision 2 of
    # v2)". None when this row is not a rework.
    resubmission_root_version: int | None = None
    resubmission_number: int = 0
    # plan §12.3/§12.7 — a declined edit's Close (final). `closed_kind` is
    # 'author' or 'superseded' (a newer version went live while it was open;
    # `closed_by_version` = that version, set iff superseded).
    closed_at: datetime | None = None
    closed_kind: Literal["author", "superseded"] | None = None
    closed_by_version: int | None = None
    # plan_thread_pending_edit_update_2026-11-10 §3.1/§3.4 — how many times
    # the author updated this pending edit in place (the stale-check token:
    # send it back as `expected_edit_count`), and when they last did
    # (None = never updated since submit).
    edit_count: int = 0
    updated_at: datetime | None = None


class ThreadRevisionDetail(ThreadRevisionSummary):
    content: str
    mentions: list[MentionEntry] = Field(default_factory=list)


class RevisionDecisionRequest(BaseModel):
    """Body of `POST /threads/{id}/revisions/{rid}/approve`. `overwrite` is
    the explicit, opt-in confirmation that approving this revision may mark
    earlier pending ones `overwritten` and unreachable (owner decision 4).
    Absent/false, an out-of-order approve is refused with 409
    `earlier_revisions_pending`.

    `expected_edit_count` (plan_thread_pending_edit_update §3.3): the
    revision's `edit_count` as the reviewer read it. A mismatch is 409
    `revision_changed` (the author updated it meanwhile); None skips the
    check (scripts, older clients)."""

    overwrite: bool = False
    expected_edit_count: int | None = None


class ThreadDecisionRequest(BaseModel):
    """OPTIONAL body of `POST /threads/{id}/approve`
    (plan_thread_pending_edit_update §3.8, U9): the pending thread's
    `edit_count` as the reviewer read it. A mismatch is 409
    `thread_changed`; None or no body skips the check."""

    expected_edit_count: int | None = None


# plan_thread_reject_resubmit_2026-11-07.md §3/D1 — a reason is plain text,
# trimmed, 1..1000 code points, never markdown, never editable afterwards.
MAX_REJECTION_REASON_LENGTH = 1000


class RejectRequest(BaseModel):
    """REQUIRED body of BOTH reject routes — `POST /threads/{id}/reject` and
    `POST /threads/{id}/revisions/{rid}/reject` (owner decision 3). A
    bodiless call is a 422, as is an empty / whitespace-only reason or one
    over 1000 characters. Separate from `RevisionDecisionRequest` (the
    approve route's optional `{overwrite}` body), which is unchanged.

    `expected_edit_count` (plan_thread_pending_edit_update §3.3/§3.8): the
    stale-check token — the revision's or pending thread's `edit_count` as
    the reviewer read it. A mismatch is 409 `revision_changed` /
    `thread_changed`; None skips the check."""

    reason: str
    expected_edit_count: int | None = None

    @field_validator("reason")
    @classmethod
    def _check_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A reason is required")
        if len(value) > MAX_REJECTION_REASON_LENGTH:
            raise ValueError(
                f"Reason must be at most {MAX_REJECTION_REASON_LENGTH} characters"
            )
        return value


class ThreadResubmitRequest(BaseModel):
    """`POST /threads/{id}/resubmit` — a FULL snapshot, every field required
    (the create body's shape, `mentions` included: an omitted array would be
    ambiguous between "keep" and "clear"). Must differ from the declined
    version in title, content or the set of mentioned emails, else 409
    `unchanged_resubmission` (owner decisions 6/7)."""

    title: str
    content: str
    mentions: list[MentionInput]

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        return _validate_title(value)

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        return _validate_content(value)


class RevisionResubmitRequest(ThreadResubmitRequest):
    """`POST /threads/{id}/revisions/{rid}/resubmit` — the rework of a
    declined edit. `overwrite` is only read when the author has since become
    an editor (D5: the rework goes live through the editor path, with its
    409 `earlier_revisions_pending` / `overwrite` rule)."""

    overwrite: bool = False


# 'published' (plan §12.8 G3) is SYNTHESIZED, never stored: the final round
# of a resubmission that an editor-author published themselves (D5), which
# writes no decision row (M5).
ThreadSubmissionStatus = Literal["pending", "approved", "rejected", "published"]


class ThreadSubmissionRound(BaseModel):
    """One round of a thread's submission timeline
    (`GET /threads/{id}/submission-history`, plan §4.6): every decided round
    from `thread_submissions`, oldest first, plus a SYNTHESIZED `pending`
    round (from the live thread columns, `reviewed_*`/`reason` None) when
    the thread is pending, or a SYNTHESIZED `published` round (snapshot = v1,
    reviewer = v1's publisher) when an editor-author's resubmission went live
    without a decision (plan §12.8 G3). `round` 0 is the original
    submission, n the n-th resubmission ("Revision n"). `reason` is None on
    an approval / publication and on a decline recorded before reasons
    existed."""

    round: int
    status: ThreadSubmissionStatus
    title: str
    content: str
    mentions: list[MentionEntry] = Field(default_factory=list)
    reason: str | None = None
    submitted_by_email: str
    submitted_by_name: str | None = None
    submitted_at: datetime
    reviewed_by_email: str | None = None
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None


class ThreadRoundDecision(BaseModel):
    """A decided round without its snapshot — `ThreadModerationRow.
    last_decision` on a grouped History card. `published` = the synthesized
    G3 round (an editor-author's self-published resubmission, plan §12.8)."""

    round: int
    status: Literal["approved", "rejected", "published"]
    reason: str | None = None
    reviewed_by_email: str
    reviewed_by_name: str | None = None
    reviewed_at: datetime


class PreviousRejection(BaseModel):
    """`ThreadModerationRow.previous_rejection` — the latest declined round
    of a pending RESUBMISSION (pending + `resubmission_count > 0`), so the
    Pending card can show "Previously declined by X: <reason>"."""

    round: int
    reason: str | None = None
    reviewed_by_email: str
    reviewed_by_name: str | None = None
    reviewed_at: datetime


class DeclinedThreadItem(BaseModel):
    """A declined NEW thread in its author's inbox."""

    kind: Literal["thread"] = "thread"
    thread_id: int
    title: str
    content_excerpt: str = ""
    resubmission_count: int = 0
    reason: str | None = None
    declined_by_email: str | None = None
    declined_by_name: str | None = None
    declined_at: datetime | None = None
    # plan §12.7 — set on items in `DeclinedItemsResponse.closed` only.
    # Always 'author' for a thread.
    closed_at: datetime | None = None
    closed_kind: Literal["author"] | None = None
    # plan_my_revisions §4.1 — the item's widget, on both endpoints (the
    # cross-widget page names it on every row; one item shape for both).
    component_id: int = 0
    component_link: str = ""
    widget_title: str = ""
    location_label: str | None = None


class DeclinedEditItem(BaseModel):
    """A declined EDIT of a published thread in its submitter's inbox.
    `title`/`content_excerpt` are the declined revision's; `thread_title`
    is the live thread's."""

    kind: Literal["edit"] = "edit"
    thread_id: int
    revision_id: int
    version: int
    title: str
    content_excerpt: str = ""
    thread_title: str
    resubmission_number: int = 0
    reason: str | None = None
    declined_by_email: str | None = None
    declined_by_name: str | None = None
    declined_at: datetime | None = None
    # plan §12.7 — set on items in `DeclinedItemsResponse.closed` only.
    closed_at: datetime | None = None
    closed_kind: Literal["author", "superseded"] | None = None
    closed_by_version: int | None = None
    # plan_my_revisions §4.1 — see `DeclinedThreadItem`.
    component_id: int = 0
    component_link: str = ""
    widget_title: str = ""
    location_label: str | None = None


DeclinedItem = Annotated[Union[DeclinedThreadItem, DeclinedEditItem], Field(discriminator="kind")]


class PendingThreadItem(BaseModel):
    """plan_my_revisions §4.2 (M5) — the caller's own NEW thread awaiting
    review, read-only on the "Awaiting review" tab. `resubmission_count`
    > 0 is a resubmission ("Revision N")."""

    kind: Literal["thread"] = "thread"
    thread_id: int
    title: str
    content_excerpt: str = ""
    resubmission_count: int = 0
    submitted_at: datetime | None = None
    # The author's last in-place edit while pending (`threads.edited_at`).
    edited_at: datetime | None = None
    component_id: int = 0
    component_link: str = ""
    widget_title: str = ""
    location_label: str | None = None


class PendingEditItem(BaseModel):
    """plan_my_revisions §4.2 (M5) — the caller's own EDIT awaiting review.
    `title`/`content_excerpt` are the pending revision's (its CURRENT text —
    it is updated in place, plan_thread_pending_edit_update U1);
    `thread_title` is the live thread's. `updated_at`/`edit_count` move on
    every in-place update ("Edited · time")."""

    kind: Literal["edit"] = "edit"
    thread_id: int
    revision_id: int
    version: int
    title: str
    content_excerpt: str = ""
    thread_title: str
    resubmission_number: int = 0
    resubmission_of_version: int | None = None
    submitted_at: datetime | None = None
    updated_at: datetime | None = None
    edit_count: int = 0
    component_id: int = 0
    component_link: str = ""
    widget_title: str = ""
    location_label: str | None = None


PendingItem = Annotated[Union[PendingThreadItem, PendingEditItem], Field(discriminator="kind")]


class DeclinedItemsResponse(BaseModel):
    """`GET /threads/component/{link}/declined` — the caller's own declined
    items on one widget (plan §4.7, amended §12.7).

    `items`: the OPEN ones (declined, not reworked, not closed), newest
    decline first, capped at `DECLINED_ITEMS_CAP` (100) with `truncated`.
    `closed`: the CLOSED ones (by the author, or superseded by a newer live
    version), newest `closed_at` first, capped at `CLOSED_ITEMS_CAP` (50)
    with `closed_truncated` — read-only; never counted in
    `declined_count`. Not paginated. Everything empty for a no-subject
    caller."""

    items: list[DeclinedItem] = Field(default_factory=list)
    truncated: bool = False
    closed: list[DeclinedItem] = Field(default_factory=list)
    closed_truncated: bool = False


class MyRevisionsResponse(DeclinedItemsResponse):
    """`GET /threads/me/revisions` (plan_my_revisions §4.2–4.3) — the same
    two lists as the per-widget inbox, across EVERY thread widget the caller
    can still view, plus `pending` (M5: their own threads and edits awaiting
    review, newest submission first, capped at 100 with `pending_truncated`).
    Items of a widget the caller can no longer view are neither listed nor
    counted. With `view_as` pairs the items are still the caller's own, but
    only on widgets the pairs can view (plus content shared directly with
    the caller); with `anonymous` everything is empty (M7). `view_as` is
    true in both cases."""

    pending: list[PendingItem] = Field(default_factory=list)
    pending_truncated: bool = False
    view_as: bool = False


class MyRevisionsSummary(BaseModel):
    """`GET /threads/me/revisions/summary` (plan_my_revisions §4.1) — polled
    every 60 s by every signed-in user; ETag'd like the moderation summary.
    `open_count` is the sidebar badge; `has_any` decides whether the
    sidebar item shows at all (M4). Every count follows the list's exact
    filter, View As included, so the badge matches the list."""

    open_count: int = 0
    closed_count: int = 0
    pending_count: int = 0
    has_any: bool = False
    view_as: bool = False


class ThreadDetail(ThreadSummary):
    """Adds the body — returned by create/update, which the list endpoint
    deliberately omits (plan §4.1 lists no `content` field on the list
    response; a 20-row page of full markdown bodies is not what the list
    view needs).

    `pending_revisions` (plan_thread_edit_versioning §3) — the thread's
    staged edits awaiting review, oldest version first, same scoping as
    `pending_revision_count` (author or component editor, else `[]`). No
    `content` on these; the body comes from `GET .../revisions/{id}`.

    `viewer_is_editor` (phase B, owner-approved 2026-09-23) — whether the
    CALLER is an editor of this thread's widget or any ancestor
    (`_is_component_editor`, the exact predicate `update_thread_by_id` uses
    to choose between going live and staging). The author's edit composer
    needs it: its base is the latest pending revision for a non-editor (the
    staged path's base rule) but always the LIVE thread for an editor (the
    editor path publishes over live). Nothing about the caller's own
    authority is secret to them, so it is not scoped.

    `open_declined_revision` (plan_thread_pending_edit_update §3.6, U5) —
    the caller's newest OPEN declined edit of this thread (rejected, not
    closed, not reworked), filled ONLY when the caller is the thread's
    author; None for everyone else. While it is set, a non-editor author
    cannot create a new edit (PATCH → 409 `declined_edit_open`) — they
    resubmit or close it first; updating an existing pending edit stays
    allowed.

    `closed_at` / `closed_kind` (plan_my_revisions §5.4, phase B drift 1) —
    the thread's own Close state: set only on a `rejected` thread its author
    closed (`closed_kind` is then always 'author'). Only the author or an
    editor can read a rejected thread at all, so nothing new is exposed."""

    content: str
    pending_revisions: list[ThreadRevisionSummary] = Field(default_factory=list)
    viewer_is_editor: bool = False
    open_declined_revision: ThreadRevisionSummary | None = None
    closed_at: datetime | None = None
    closed_kind: Literal["author"] | None = None


class ThreadUpdateResult(BaseModel):
    """PATCH /threads/{id}'s response (plan_thread_edit_versioning §3,
    amended 2026-09-23). `applied=True`: the edit is live — `thread` is the
    new live content and `revision` the auto-approved `origin='editor'`
    revision it became (null for an edit of a still-PENDING thread, which
    has no version history yet, and for a no-op). `applied=False`: the edit
    was STAGED — `thread` carries the UNCHANGED live content and `revision`
    the pending `origin='author'` snapshot. An explicit flag, not a
    status-code or diff-the-response convention, because the caller has to
    render two very different outcomes.

    A PATCH that changes nothing against its base writes nothing: vs the
    live thread it reads `applied=True, revision=None`; vs the author's
    latest pending revision it reads `applied=False, revision=<that existing
    revision>` (owner-approved 2026-09-23).

    plan_thread_pending_edit_update_2026-11-10 (U1): a non-editor's save
    while they already have a pending edit UPDATES that edit in place —
    `applied=False` and `revision` is the SAME row (same id and version),
    with `edit_count` one higher. Compare `edit_count` before and after to
    tell "updated" from "nothing changed"."""

    applied: bool
    thread: ThreadDetail
    revision: ThreadRevisionSummary | None = None


class ThreadListResponse(BaseModel):
    items: list[ThreadSummary] = Field(default_factory=list)
    next_cursor: str | None = None
    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")
    # plan_thread_reject_resubmit §4.7 — how many of the CALLER'S OWN items
    # on this widget await their changes (declined threads + declined,
    # not-yet-reworked edits — OPEN only, closed ones never count, §12.7). Scoped
    # server-side: 0 for every other caller and for no-subject callers.
    # Drives the widget's "Revisions (N)" button through the existing poll.
    declined_count: int = 0
    # 2026-11-13 — the caller's OWN items on this widget awaiting review.
    # They no longer appear in `items` (approved threads only); the widget
    # shows these two counts in its banner instead, and the author updates
    # them from My Revisions. Same scoping as `declined_count`.
    pending_count: int = 0
    pending_edit_count: int = 0


class ThreadModerationRow(ThreadSummary):
    """One row of the pending queue / history table
    (plan_thread_moderation_2026-09-18.md §4.2, §4.3) — a thread summary
    plus WHERE it lives, since the moderation page shows threads from MANY
    widgets across the hub at once, unlike the widget's own list (which is
    always scoped to one component the caller already knows).

    Threads Management only — NEW threads. Staged edits never appear here
    (plan_thread_edit_versioning amendment A4, 2026-09-23); they have their
    own Revision Management section and row type,
    `ThreadRevisionModerationRow`."""

    component_link: str
    widget_title: str
    location_label: str
    # plan_thread_reject_resubmit_2026-11-07.md §3/§4.6.
    # The author's Close of a declined thread (plan §12.3) — History shows
    # "Closed by author". `closed_kind` is always 'author' on threads.
    closed_at: datetime | None = None
    closed_kind: Literal["author"] | None = None
    # Pending rows: the latest declined round, only for a pending
    # RESUBMISSION (`resubmission_count > 0`); None otherwise.
    previous_rejection: PreviousRejection | None = None
    # History cards (grouped by thread, owner decision 13): the latest
    # decided round, how many rounds were decided, and which round numbers
    # satisfied the active filters (`[]` when unfiltered). Pending-queue
    # rows and decide responses carry the same fields from the same rounds.
    last_decision: ThreadRoundDecision | None = None
    decision_count: int = 0
    matched_rounds: list[int] = Field(default_factory=list)


class ThreadRevisionModerationRow(ThreadRevisionSummary):
    """One row of Revision Management's Pending or History tab
    (plan_thread_edit_versioning amendment A4, 2026-09-23) — a revision
    plus WHERE its thread lives (same `component_link` / `widget_title` /
    `location_label` as `ThreadModerationRow`) and the thread's CURRENT
    live title/version, so a card can say "v3 proposed for 'X' (live: v1)".
    `title`/`content_excerpt` (inherited) are the REVISION's.

    `earlier_pending_count`: how many of the same thread's pending revisions
    have a lower version — lets a Pending card warn before the editor clicks
    Approve. Always 0 for a non-pending row."""

    component_id: int
    component_link: str
    widget_title: str
    location_label: str
    thread_title: str
    thread_version: int
    earlier_pending_count: int = 0
    # History with `group=thread|widget` only: how many rows the whole group
    # holds under the active filters (it may continue on the next page).
    group_size: int | None = None


class ThreadRevisionModerationListResponse(BaseModel):
    items: list[ThreadRevisionModerationRow] = Field(default_factory=list)
    next_cursor: str | None = None


class RevisionPerson(BaseModel):
    """One option of a Revision History person filter."""

    email: str
    name: str | None = None


class ThreadRevisionHistoryFacets(BaseModel):
    """`GET /threads/revision-moderation/history/facets` — the distinct
    submitters (`authors`) and deciders (`reviewers`) across the caller's
    moderated set's non-pending revisions, for the History tab's two person
    filters. Sorted by name, then email."""

    authors: list[RevisionPerson] = Field(default_factory=list)
    reviewers: list[RevisionPerson] = Field(default_factory=list)


class ThreadHistoryFacets(BaseModel):
    """`GET /threads/moderation/history/facets` — Threads Management's
    History person filters, the same shape as `ThreadRevisionHistoryFacets`:
    the distinct thread authors (`authors`) and deciders (`reviewers`)
    across the caller's moderated set's decided threads. Sorted by name,
    then email."""

    authors: list[RevisionPerson] = Field(default_factory=list)
    reviewers: list[RevisionPerson] = Field(default_factory=list)


class ThreadRevisionModerationSummary(BaseModel):
    """`GET /threads/revision-moderation/summary` — Revision Management's
    own sidebar badge (amendment A4), polled with the same ETag/304/no-store
    shape as `ThreadModerationSummary`. `pending_count` counts pending
    revisions in the moderated set only; Threads Management's summary counts
    new threads only."""

    can_moderate: bool
    moderated_component_count: int
    pending_count: int
    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


class ThreadDetailViewAsResponse(ThreadDetail):
    """`GET /threads/{id}` — `ThreadDetail` plus the View As echo fields
    (kept off `ThreadDetail` itself, which create/update also return)."""

    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


class ThreadModerationListResponse(BaseModel):
    items: list[ThreadModerationRow] = Field(default_factory=list)
    next_cursor: str | None = None


class ThreadHistoryDecision(BaseModel):
    """The ONE decision a Threads Management History row stands for — a
    stored `thread_submissions` round (2026-11-09 history-table rework:
    one row per decision, replacing owner decision 13's one row per
    thread). `title` is the snapshot that was decided; `round` 0 is the
    original submission ("New thread"), n the n-th resubmission."""

    submission_id: int
    round: int
    status: Literal["approved", "rejected"]
    title: str
    reason: str | None = None
    submitted_at: datetime
    reviewed_by_email: str
    reviewed_by_name: str | None = None
    reviewed_at: datetime


class ThreadHistoryRow(ThreadModerationRow):
    """`GET /threads/moderation/history` row: the thread as it is NOW (the
    inherited `ThreadModerationRow`, which the review modal reads) plus the
    decision this row is about. Several rows can share one thread `id`, so
    key rows on `decision.submission_id`."""

    decision: ThreadHistoryDecision
    # `group=thread|widget` only: rows in the whole group under the filters.
    group_size: int | None = None


class ThreadHistoryListResponse(BaseModel):
    items: list[ThreadHistoryRow] = Field(default_factory=list)
    next_cursor: str | None = None


# plan_thread_review_merge_2026-11-11.md §5 B2/B3 — Thread Review's ONE
# activity row: a stored `thread_submissions` round ("s<id>") or a decided
# `thread_revisions` row ("r<id>"), with the v1 `original` of a thread that
# has an approved round dropped (the same event as that round).
ThreadActivityKind = Literal["new", "resubmission", "edit", "editor_edit", "published_directly"]
ThreadActivityOutcome = Literal["approved", "rejected", "overwritten", "published_directly"]


class ThreadActivityRow(BaseModel):
    """One Thread Review History row (`GET /threads/moderation/activity`) or
    one lifecycle entry (`GET /threads/{id}/timeline`).

    - `kind`: `new` (round 0) / `resubmission` (round > 0) for a
      submission; `edit` (author), `editor_edit`, `published_directly`
      (a kept v1 `original`) for a revision.
    - `outcome`: the decision. Editor edits and kept originals read
      `published_directly` (nobody reviewed them). Timeline only: `pending`.
    - `title` is the DECIDED snapshot's; `thread_title` / `thread_status` /
      `thread_version` are the thread NOW.
    - `closed_*`: a submission row carries the thread's Close only on its
      LAST declined round; a revision row carries its own.
    - `edit_count` / `updated_at`: pending timeline entries only."""

    key: str
    source: Literal["submission", "revision"]
    source_id: int | None = None
    thread_id: int
    kind: ThreadActivityKind
    outcome: Literal["approved", "rejected", "overwritten", "published_directly", "pending"]
    round: int | None = None
    version: int | None = None
    resubmission_number: int = 0
    resubmission_of_version: int | None = None
    resubmission_root_version: int | None = None
    title: str
    thread_title: str
    thread_status: str
    thread_version: int
    component_id: int
    component_link: str
    widget_title: str
    location_label: str
    submitted_by_email: str
    submitted_by_name: str | None = None
    submitted_at: datetime | None = None
    decided_by_email: str | None = None
    decided_by_name: str | None = None
    decided_at: datetime | None = None
    reason: str | None = None
    closed_at: datetime | None = None
    closed_kind: Literal["author", "superseded"] | None = None
    closed_by_version: int | None = None
    published_as_v1: bool = False
    can_open_in_hub: bool = False
    group_size: int | None = None
    edit_count: int | None = None
    updated_at: datetime | None = None


class ThreadActivityListResponse(BaseModel):
    items: list[ThreadActivityRow] = Field(default_factory=list)
    next_cursor: str | None = None


class ThreadActivityWidget(BaseModel):
    component_link: str
    widget_title: str
    location_label: str


class ThreadActivityFacets(BaseModel):
    """`GET /threads/moderation/activity/facets` — the distinct authors,
    deciders and widgets of the caller's deduplicated activity rows."""

    authors: list[RevisionPerson] = Field(default_factory=list)
    reviewers: list[RevisionPerson] = Field(default_factory=list)
    widgets: list[ThreadActivityWidget] = Field(default_factory=list)


class ThreadTimelineResponse(BaseModel):
    """`GET /threads/{id}/timeline` — every activity row of one thread,
    oldest first (the NEWEST `THREAD_TIMELINE_CAP` when `truncated`), then
    its pending entries (the pending round, pending edits by version)."""

    thread_id: int
    items: list[ThreadActivityRow] = Field(default_factory=list)
    truncated: bool = False


class ThreadModerationSummary(BaseModel):
    """`GET /threads/moderation/summary` (plan §4.2, §5.7) — polled like the
    notification bell; the router pairs this with an ETag for the same
    304-on-unchanged shape as `UnreadCountResponse`."""

    can_moderate: bool
    moderated_component_count: int
    pending_count: int
    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


class ThreadWidgetCounts(BaseModel):
    """`GET /threads/component/{link}/counts` (followups plan §4.2) — an
    editor-only, all-status aggregate (unlike every list endpoint in this
    module, which scopes to `approved OR (own AND pending/rejected)`), for
    the widget-removal typed-confirmation dialog: it needs the TRUE totals,
    including other authors' pending/rejected threads that `ON DELETE
    CASCADE` would destroy along with the widget but that the widget's own
    list never shows the caller."""

    thread_count: int
    comment_count: int
    pending_count: int


class CommentSummary(BaseModel):
    id: int
    thread_id: int
    content: str
    author_email: str
    author_name: str | None
    # Same terms as ThreadSummary — two counts, no net score (D10).
    up_count: int
    down_count: int
    created_at: datetime
    edited_at: datetime | None
    my_vote: Literal[1, -1, 0]
    mentions: list[MentionEntry] = Field(default_factory=list)


class CommentListResponse(BaseModel):
    items: list[CommentSummary] = Field(default_factory=list)
    next_cursor: str | None = None
    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


class VoteResponse(BaseModel):
    """Both fresh counts and the caller's new vote state, so the UI
    reconciles rather than guesses (plan §4.4). No net score (D10)."""

    up_count: int
    down_count: int
    my_vote: Literal[1, -1, 0]


class VoterEntry(BaseModel):
    """One person on a post's or comment's likes/dislikes list
    (plan_thread_reactions_list_and_card_body_2026-12-05.md L1, D2/S4).
    Exactly these four fields: the service builds each entry field by field
    from a column-limited `users` lookup, never from a whole `UserV2` row.

    `name` is None when no `users` row matches the vote's email (the client
    shows `email` instead); a soft-deleted person keeps their name but gets
    no headshot (D3). `voted_at` is the vote row's `updated_at`, so switching
    sides moves the person to the top of the other list (D1)."""

    name: str | None
    email: str
    headshot_url: str | None
    voted_at: datetime


class VoterListResponse(BaseModel):
    """One page of `GET /threads/{id}/voters` or
    `GET /threads/comments/{id}/voters`: one side only (`value` 1 or -1),
    newest vote first, at most `thread_service.VOTERS_PAGE_SIZE` items."""

    items: list[VoterEntry] = Field(default_factory=list)
    next_cursor: str | None = None
    view_as: bool = Field(
        default=False,
        description="True when computed from the View As parameters (`view_as` pairs).",
    )
    view_as_from: str | None = Field(default=None, description="The `view_as_from` audit email, echoed back under View As; null when none was sent or without `view_as` pairs.")


# ---------------------------------------------------------
# Notifications (plan §3.4, §4.5, §7 — Phase 4)
# ---------------------------------------------------------


class NotificationEntry(BaseModel):
    """One row of `GET /notifications` (plan §7.2's panel row content:
    actor name, a type-keyed phrase the frontend derives from `type`, the
    thread title, the excerpt, and a relative timestamp computed
    client-side from `created_at`).

    `thread_title` and `component_link` are NOT stored on the
    `notifications` row itself (plan §3.4 lists no such columns) — they are
    joined live from the thread/component at read time. This is
    deliberately unlike `mentions`' `name`/`token` snapshots (plan §3.6's
    "display snapshot is not an anchor"): a snapshot exists to survive an
    identity change (an email, a name); a thread's title has no such
    problem; a live join is simply the current, correct title, and it
    costs nothing extra since the notification can only exist while its
    thread does (`ON DELETE CASCADE`, plan §3.4 — "no orphan state and no
    tombstone").

    The Airtable sync's two types (`airtable_sync_started` /
    `airtable_sync_finished`, v1 plan §9) have no thread: `thread_id`,
    `thread_title` and `component_link` are None, and `link` is the in-app
    path to open. Thread notifications always carry the three and a None
    `link`."""

    id: int
    type: str
    # 'threads' | 'tasks' | 'airtable_sync'; None on rows written before the
    # column existed.
    category: str | None = None
    actor_email: str | None
    actor_name: str | None
    thread_id: int | None
    thread_title: str | None
    component_link: str | None
    excerpt: str | None
    link: str | None = None
    read_at: datetime | None
    created_at: datetime


class NotificationListResponse(BaseModel):
    items: list[NotificationEntry] = Field(default_factory=list)
    next_cursor: str | None = None


class UnreadCountResponse(BaseModel):
    """plan §4.5 — derived every time via `COUNT(*)`, never cached. The
    router also returns this value baked into an `ETag`
    (`"{count}-{max_id}"`) so an unchanged poll can 304 — see
    `thread_service.get_unread_notification_count`."""

    count: int
