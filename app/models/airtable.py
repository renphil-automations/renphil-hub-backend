"""Pydantic schemas for Airtable analytics endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.helpers.airtable_formulas import WidgetFilters

# Why a widget response is blocked (`personalize_blocked=True`), when the
# server knows a more specific cause than "a filter could not be applied".
BLOCKED_REASON_DESCRIPTION = (
    "Set only with `personalize_blocked`. 'program_field_missing': the "
    "program filter's saved field no longer exists in the Airtable table "
    "(renamed or deleted), so nobody, All Scopes holders included, is shown "
    "rows until an editor picks the field again. 'field_missing' "
    "(plan_airtable_field_ids §4.4): another field the widget uses (a "
    "column, a filter, the sum, count or group field, the email field) was "
    "deleted in Airtable, confirmed from a field list read just now; nobody "
    "is shown data until an editor picks another field or removes it. When "
    "the program field is among the deleted ones, 'program_field_missing' "
    "wins. Null: the generic blocked case (a filter is on but could not be "
    "applied)."
)


# plan_airtable_field_ids §4.4 (FI-4): fields the widget's settings name
# that a field list read just now no longer has. Sent to every caller; the
# frontend shows the names to editors only.
class DeletedFieldsKeys(BaseModel):
    missing_fields: list[str] = Field(
        default_factory=list,
        description=(
            "Last known names of the deleted fields that block the widget "
            "(`blocked_reason` 'field_missing' or 'program_field_missing'). "
            "Empty when nothing used is deleted."
        ),
    )
    missing_detail_fields: list[str] = Field(
        default_factory=list,
        description=(
            "Click-through detail fields (`drilldownFields`) that were deleted. "
            "They don't block: the number or chart shows and the click-through "
            "list leaves those lines out."
        ),
    )
    missing_title_field: str | None = Field(
        default=None,
        description=(
            "The click-through title field (`drilldownTitleField`), when it was "
            "deleted. It doesn't block: the number or chart shows and the "
            "click-through is off, as when no title field is set."
        ),
    )
    inactive_missing_fields: list[str] = Field(
        default_factory=list,
        description=(
            "Deleted fields the widget saves but does not use right now (a sum "
            "field while counting, the email field while the email filter is "
            "off, a filter condition the filter leaves out). Never blocks."
        ),
    )


class AirtableRecord(BaseModel):
    """A single Airtable record as returned by the REST API (raw fields)."""

    id: str
    fields: dict[str, Any] = Field(default_factory=dict)
    createdTime: str | None = None


class AirtablePreviewResponse(BaseModel):
    """Generic read-only preview of an arbitrary Airtable table/view, used
    by the dashboard's Airtable widget. Unlike the typed record endpoints,
    field names here are whatever the source Airtable table defines."""

    base_id: str
    table_id: str
    view_id: str | None = None
    fields: list[str] = Field(
        default_factory=list,
        description="Union of field names seen across the returned rows, in first-seen order.",
    )
    rows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Each row's raw Airtable 'fields' dict, plus its record 'id'.",
    )


class AirtableWidgetRowsResponse(DeletedFieldsKeys):
    """One page of rows for a dashboard Airtable widget, fetched server-side.

    Unlike `AirtablePreviewResponse` this is cursor-paginated and carries no
    caller-supplied query: the formula is built on the server from the
    widget's stored config plus the authenticated caller's email.
    """

    base_id: str
    table_id: str
    view_id: str | None = None
    fields: list[str] = Field(
        default_factory=list,
        description=(
            "Column names for this widget, in the admin's configured order "
            "when one is set. Stable across pages."
        ),
    )
    rows: list[dict[str, Any]] = Field(default_factory=list)
    next_cursor: str | None = Field(
        default=None,
        description=(
            "Opaque cursor for the next page, or null on the last page. Pass "
            "it back as `cursor`. Treat it as strictly opaque: it may be a "
            "synthetic cache-relative cursor or a real Airtable offset "
            "depending on whether this widget's rows are cached, either of "
            "which can go stale — on an error, restart from the first page."
        ),
    )
    personalize_blocked: bool = Field(
        default=False,
        description=(
            "True when personalization is enabled but could not be applied, "
            "so NO rows were returned. Distinguishes 'you legitimately have "
            "no rows' from 'the filter could not run' — the response is empty "
            "either way, because falling back to unfiltered rows would defeat "
            "the point."
        ),
    )
    blocked_reason: str | None = Field(
        default=None,
        description=BLOCKED_REASON_DESCRIPTION,
    )
    field_types: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Best-effort Airtable field-type hint per column ('url' or "
            "'select'), for typed cell rendering. A column absent here "
            "renders as plain text — either its type has no special "
            "rendering, or the widget's token lacks the schema.bases:read "
            "scope needed to discover it."
        ),
    )
    # plan_airtable_field_ids §5 (FI-3). Rows stay labelled by current
    # names; these let a client that holds field IDs (FI-6) label them.
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field ID -> current name for every field the widget's settings "
            "reference (a missing field's last known name included). Empty "
            "when the widget is read by name (no field list)."
        ),
    )
    field_ids: dict[str, str] = Field(
        default_factory=dict,
        description="Current name -> field ID for the row columns. Empty when read by name.",
    )


class AirtableWidgetFullRowsResponse(DeletedFieldsKeys):
    """Whole-table view backing the viewer Filter/Sort/Group/Search toolbar
    (plan_airtable_widget_viewer_controls_2026-08-12.md §2.4, §3.1). Reads
    the SAME cached entry `AirtableWidgetRowsResponse`'s `/rows` endpoint
    warms — no second walk, no new caching mechanism.
    """

    base_id: str
    table_id: str
    view_id: str | None = None
    fields: list[str] = Field(
        default_factory=list,
        description="Column names, same ordering rule as the paginated /rows endpoint.",
    )
    field_types: dict[str, str] = Field(default_factory=dict)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    personalize_blocked: bool = Field(
        default=False,
        description="Same fail-closed meaning as the paginated /rows endpoint.",
    )
    blocked_reason: str | None = Field(default=None, description=BLOCKED_REASON_DESCRIPTION)
    available: bool = Field(
        default=True,
        description=(
            "False when the table was not cacheable at all, the cache is "
            "disabled, the viewer-controls toggle is off, or the "
            "personalize-filtered result exceeds "
            "AIRTABLE_WIDGET_FULL_VIEW_MAX_ROWS. The caller falls back to "
            "the paginated /rows view rather than erroring."
        ),
    )
    page_size: int = Field(
        description=(
            "Client-side page size for the toolbar's own pager "
            "(AIRTABLE_WIDGET_FULL_VIEW_PAGE_SIZE) — the single authority "
            "for this number lives on the server, same as the paginated "
            "widget's own page size."
        ),
    )
    # plan_airtable_field_ids §5 (FI-3). Rows stay labelled by current
    # names; these let a client that holds field IDs (FI-6) label them.
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field ID -> current name for every field the widget's settings "
            "reference (a missing field's last known name included). Empty "
            "when the widget is read by name (no field list)."
        ),
    )
    field_ids: dict[str, str] = Field(
        default_factory=dict,
        description="Current name -> field ID for the row columns. Empty when read by name.",
    )


class AirtableWidgetIndexSnapshotResponse(BaseModel):
    """PAT-free, viewer-independent snapshot used by Agent ingestion.

    Shared Airtable Table widgets may include their shared filtered rows.
    Personalized Tables and all Metric widgets intentionally return config
    only so viewer-specific values never enter a shared semantic index.
    """

    widget_type: str
    base_id: str
    table_id: str
    view_id: str | None = None

    selected_columns: list[str] = Field(default_factory=list)
    filters: WidgetFilters = Field(default_factory=list)

    personalize_enabled: bool = False
    personalize_column: str | None = None

    fields: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)

    row_data_included: bool = False
    available: bool = True
    reason: str

    aggregation: str | None = None
    sum_field: str | None = None
    metric_description: str | None = None
    metric_note: str | None = None
    metric_url: str | None = None
    # The Metric widget's visible display title (its widget data `title`,
    # NOT components.title) and its Count-dedupe settings, so the Agent can
    # describe the number correctly ("distinct organisations", not
    # "records"). The count settings are reported as stored even for Sum,
    # where the computation ignores them. Chart snapshots report the same
    # three count fields (per-group dedupe), on every chart branch.
    metric_title: str | None = None
    count_field: str | None = None
    count_distinct: bool = False
    count_ignore_empty: bool = False


class AirtableWidgetMetricResponse(DeletedFieldsKeys):
    """Single-number Count/Sum aggregation for a dashboard Airtable Metric
    widget, computed server-side over the SAME cached row set the Table
    widget's `/rows` endpoint uses (see `AirtableService.fetch_widget_metric_cached`).
    """

    base_id: str
    table_id: str
    view_id: str | None = None
    aggregation: str = Field(description="'count' or 'sum', echoed back for the caller's own bookkeeping.")
    value: float | int | None = Field(
        default=None,
        description="The computed count/sum, or null when unavailable/blocked.",
    )
    available: bool = Field(
        default=True,
        description=(
            "False when the underlying table is too large to cache (or the "
            "cache walk itself failed) — deliberately never falls back to a "
            "live partial fetch for an aggregate, since a count/sum over "
            "only some rows would be silently wrong, not just incomplete."
        ),
    )
    personalize_blocked: bool = Field(
        default=False,
        description=(
            "True when personalization is enabled but could not be applied, "
            "so no value was computed. Distinguishes 'the filter could not "
            "run' from 'the table is too large to cache' — both leave "
            "`value` null, for different reasons."
        ),
    )
    blocked_reason: str | None = Field(default=None, description=BLOCKED_REASON_DESCRIPTION)
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field ID -> current name for every field the widget's settings "
            "reference (plan_airtable_field_ids §5). Empty when read by name."
        ),
    )


class AirtableDrilldownRow(BaseModel):
    """One record in a Metric/Chart drill-down modal."""

    id: str
    fields: dict[str, Any] = Field(
        default_factory=dict,
        description="Only the widget's title field, detail fields and (for Sum) the summed field.",
    )
    group: str | None = Field(
        default=None,
        description="The record's chart group — set only when drilling into a chart's 'Other' bucket.",
    )


class AirtableWidgetDrilldownResponse(DeletedFieldsKeys):
    """The records behind a Metric widget's number, or behind one Chart
    group (bar/slice/point), for the click-to-open drill-down modal. Read
    from the SAME cached row set the widget's own aggregate uses."""

    base_id: str
    table_id: str
    view_id: str | None = None
    title_field: str = Field(description="Field shown as each row's heading.")
    fields: list[str] = Field(
        default_factory=list,
        description="Detail fields shown under the heading, in display order.",
    )
    field_types: dict[str, str] = Field(default_factory=dict)
    rows: list[AirtableDrilldownRow] = Field(default_factory=list)
    total_rows: int = Field(default=0, description="Matching records before the row cap.")
    truncated: bool = Field(
        default=False,
        description="True when `total_rows` exceeded AIRTABLE_WIDGET_FULL_VIEW_MAX_ROWS and `rows` was cut.",
    )
    available: bool = Field(
        default=True,
        description="False when the underlying table is too large to cache or the walk failed.",
    )
    personalize_blocked: bool = Field(
        default=False,
        description="Same fail-closed meaning as AirtableWidgetMetricResponse.",
    )
    blocked_reason: str | None = Field(default=None, description=BLOCKED_REASON_DESCRIPTION)
    # plan_airtable_field_ids §5 (FI-3). Rows stay labelled by current
    # names; these let a client that holds field IDs (FI-6) label them.
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field ID -> current name for every field the widget's settings "
            "reference (a missing field's last known name included). Empty "
            "when the widget is read by name (no field list)."
        ),
    )
    field_ids: dict[str, str] = Field(
        default_factory=dict,
        description="Current name -> field ID for the row columns. Empty when read by name.",
    )


class AirtableChartGroup(BaseModel):
    """One group/slice/bar of a Chart widget's aggregation."""

    label: str
    value: float | int
    is_other: bool = Field(
        default=False,
        description="True only for the single folded 'Other' remainder bucket, never a real group.",
    )


class AirtableWidgetChartResponse(DeletedFieldsKeys):
    """Grouped Count/Sum aggregation for a dashboard Airtable Chart widget,
    computed server-side over the SAME cached row set the Metric widget's
    `fetch_widget_metric_cached` uses (see
    `AirtableService.fetch_widget_chart_cached`) — one aggregate PER GROUP
    instead of one aggregate overall.
    """

    base_id: str
    table_id: str
    view_id: str | None = None
    aggregation: str = Field(description="'count' or 'sum', echoed back for the caller's own bookkeeping.")
    group_field: str = Field(default="", description="The field grouped by, echoed back.")
    groups: list[AirtableChartGroup] = Field(default_factory=list)
    total: float | int = Field(
        default=0,
        description=(
            "Sum of every returned group's value, INCLUDING 'Other' — the "
            "percentage denominator, so displayed labels sum to 100%."
        ),
    )
    other_group_count: int = Field(
        default=0,
        description="How many real groups were folded into the 'Other' bucket, if any.",
    )
    row_count: int = Field(default=0, description="Rows that fed the aggregation (post-personalize-filter).")
    available: bool = Field(
        default=True,
        description=(
            "False when the underlying table is too large to cache (or the "
            "cache walk itself failed), or the widget is not yet configured "
            "(no groupField, or no sumField while aggregation is 'sum'). "
            "Deliberately never falls back to a live partial fetch for an "
            "aggregate — same stance as AirtableWidgetMetricResponse."
        ),
    )
    personalize_blocked: bool = Field(
        default=False,
        description="Same fail-closed meaning as AirtableWidgetMetricResponse.",
    )
    blocked_reason: str | None = Field(default=None, description=BLOCKED_REASON_DESCRIPTION)
    partial: bool = Field(
        default=False,
        description=(
            "True only on the editor preview path, when no warmed cache "
            "entry could answer the request and a live, 100-record-capped "
            "read was used instead. The saved-viewer endpoint never sets "
            "this."
        ),
    )
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field ID -> current name for every field the widget's settings "
            "reference (plan_airtable_field_ids §5). Empty when read by name."
        ),
    )
    # No `field_ids_enabled` here (removed in FI-4, FI-3 review item 2): the
    # chart preview makes no schema read, so it can't know whether the token
    # reads the field list. The panel takes the flag from the editor preview.


class AirtableChartPreviewRequest(BaseModel):
    """Property Panel preview of an in-progress Chart widget's settings.

    A separate model rather than extending `AirtableEditorPreviewRequest`
    (which is `extra="forbid"` and shared with the column-discovery
    preview) — same two-shape resolution (own token, or `link` + stored
    token), plus the chart-specific aggregation fields.
    """

    model_config = ConfigDict(extra="forbid")

    link: str | None = None
    sourceUrl: str | None = None
    pat: str | None = None
    filters: WidgetFilters | None = None
    personalizeEnabled: bool = False
    personalizeColumn: str | None = None
    # Program filter (plan_airtable_program_filter_2026-11-25.md §4.1).
    # The panel's in-progress settings: the preview filters `rows` with them,
    # using the caller's own programs (PF-3), like the email filter.
    programFilterEnabled: bool = False
    programFilterColumn: str | None = None
    groupField: str | None = None
    aggregation: str = "count"
    sumField: str | None = None
    maxGroups: int | None = None
    groupSort: str = "value_desc"
    # Count-only dedupe, same names as the widget data (and the Metric's).
    # Ignored for Sum and when countField equals groupField.
    countField: str | None = None
    countDistinct: bool = False
    countIgnoreEmpty: bool = False


class AirtableEditorPreviewRequest(BaseModel):
    """Property Panel preview of an Airtable widget's in-progress settings.

    Two shapes, distinguished by whether the body carries its own token:

    * **Own token** — `pat` + `sourceUrl` supplied. Nothing is borrowed from
      storage, so any authenticated caller may do this: they already hold the
      credential they are sending.
    * **Stored token** — `link` only. The token AND the source URL both come
      from storage, and the caller must satisfy the widget's access control.

    The combination "stored token + caller-supplied `sourceUrl`" is REJECTED.
    Allowing it would let anyone holding a widget link aim that widget's
    workspace-scoped token at any other table in the workspace — a token they
    cannot even read. A different table needs its own token, supplied
    explicitly.
    """

    model_config = ConfigDict(extra="forbid")

    link: str | None = None
    sourceUrl: str | None = None
    pat: str | None = None
    selectedColumns: list[str] | None = None
    filters: WidgetFilters | None = None
    personalizeEnabled: bool = False
    personalizeColumn: str | None = None
    # Program filter (plan_airtable_program_filter_2026-11-25.md §4.1).
    # The panel's in-progress settings: the preview filters `rows` with them,
    # using the caller's own programs (PF-3), like the email filter.
    programFilterEnabled: bool = False
    programFilterColumn: str | None = None
    # Table widget default view (advanced-filters plan §11): each is
    # `{field, direction: "asc" | "desc"}` or null. Deliberately `Any`: the
    # panel sends the stored value as-is, and a malformed or stale one is
    # IGNORED (Part B decision 3, `airtable_ordering.parse_default_order`),
    # the same as on the saved paths, not a 422 that would blank the preview.
    defaultSort: Any = Field(
        default=None,
        description="In-progress default sort: {field, direction: 'asc'|'desc'}.",
    )
    defaultGroup: Any = Field(
        default=None,
        description=(
            "In-progress default grouping: {field, direction: 'asc'|'desc'}. "
            "The preview orders by it first, then by defaultSort."
        ),
    )


class AirtableFieldListEntry(BaseModel):
    """One field of a table's field list (plan_airtable_field_ids §5)."""

    id: str
    name: str


class AirtableEditorPreviewResponse(DeletedFieldsKeys):
    """Editor preview: columns discovered WITHOUT personalization, rows WITH."""

    base_id: str
    table_id: str
    view_id: str | None = None
    fields: list[str] = Field(
        default_factory=list,
        description=(
            "Column names, computed WITHOUT personalization so the dropdowns "
            "populate even when the admin's own row set is empty."
        ),
    )
    rows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Rows as the admin themselves would see them.",
    )
    personalize_blocked: bool = False
    blocked_reason: str | None = Field(default=None, description=BLOCKED_REASON_DESCRIPTION)
    unpersonalized_row_count: int = Field(
        default=0,
        description=(
            "Rows matching the filters before personalization. Lets the panel "
            "distinguish 'personalize works, you have no rows' from 'the "
            "personalize column matches nothing' — both look identical "
            "otherwise."
        ),
    )
    field_types: dict[str, str] = Field(default_factory=dict)
    field_types_available: bool = Field(
        default=True,
        description=(
            "False when the schema fetch itself failed (e.g. the widget's "
            "token lacks the schema.bases:read scope) — distinct from a "
            "table that legitimately has no URL/select columns, which "
            "returns field_types={} with this still True."
        ),
    )
    # Program filter config panel (plan_airtable_program_filter_2026-11-25.md
    # §5.3, PF-4). Defaults keep older clients working.
    program_filter_fields: list[str] | None = Field(
        default=None,
        description=(
            "Fields the program filter can use (D7), in table order, from the "
            "same schema read as field_types. Null when the schema could not "
            "be read (field_types_available=false): the panel then lists "
            "every field. [] means the table has no usable field."
        ),
    )
    program_filter_unmatched: list[str] = Field(
        default_factory=list,
        description=(
            "Up to 20 entries of the chosen program field, as they appear in "
            "the previewed rows (trimmed), that match no Hub program or "
            "cluster scope. Read from the rows before either filter. Empty "
            "when the filter is off, has no field, or its field is missing."
        ),
    )
    program_filter_unmatched_count: int = Field(
        default=0,
        description=(
            "Number of distinct unmatched entries (compared normalized); may "
            "exceed the length of program_filter_unmatched."
        ),
    )
    # plan_airtable_field_ids F9, §5 (FI-3). Defaults keep older clients
    # working.
    field_ids_enabled: bool = Field(
        default=False,
        description=(
            "True when the panel's pickers should save field IDs: "
            "AIRTABLE_FIELD_ID_CONVERSION is on AND this token could read the "
            "table's field list (otherwise field_list is null and the panel "
            "saves names, as before)."
        ),
    )
    field_list: list[AirtableFieldListEntry] | None = Field(
        default=None,
        description=(
            "Every field of the table as {id, name}, in table order, from the "
            "preview's schema read. Null when the token can't read the schema."
        ),
    )
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field ID -> current name for every field the request's settings "
            "reference, so saved IDs can be labelled."
        ),
    )
    # Gap-fix plan G3.1: the same map the rows responses carry, so the
    # editor keys browser state (column widths) by ID exactly as the viewer
    # does, whatever `field_ids_enabled` says.
    field_ids: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Current name -> field ID for the preview's columns, when the read "
            "goes by ID (a fieldNames record or saved IDs). Empty on the name path."
        ),
    )


class AirtableComponentConfigResponse(BaseModel):
    """Non-secret view of a dashboard Airtable widget's stored configuration.

    Deliberately never carries the PAT: `hasPat` reports whether one is
    stored, and `patHint` identifies which token it is (the `pat<id>` prefix
    Airtable's own token UI shows) so an admin can match a widget against a
    token they are about to revoke.
    """

    link: str
    sourceUrl: str = ""
    personalizeEnabled: bool = False
    personalizeColumn: str | None = None
    # Program filter (plan_airtable_program_filter_2026-11-25.md §4.1).
    # Absent in storage = off.
    programFilterEnabled: bool = False
    programFilterColumn: str | None = None
    hasPat: bool = False
    patHint: str | None = Field(
        default=None,
        description=(
            "Non-secret identifier of the stored token (its `pat<id>` prefix, "
            "or a short digest if the token's shape is unrecognised). Null "
            "when no PAT is stored."
        ),
    )
    patUnreadable: bool = Field(
        default=False,
        description=(
            "True when a token is stored (hasPat) but the server can't read it, "
            "e.g. it was encrypted with a key this server doesn't have "
            "(plan_airtable_pat_encryption_2026-12-08.md D8). patHint is then "
            "null and the widget reads as having no token until it is entered again."
        ),
    )
    patUpdatedAt: str | None = Field(
        default=None,
        description="ISO-8601 timestamp of the last PAT change, if any.",
    )
    access_control: dict[str, Any] | None = None
    field_names: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Read-only. Field ID → current name for every field the stored "
            "settings reference (plan_airtable_field_ids F1, §5), so the panel "
            "can label saved IDs without a preview. Never the older names. Empty "
            "until the server has read this widget's field list."
        ),
    )
    search_updates: list[dict[str, Any]] = Field(default_factory=list)


class AirtableComponentConfigUpdate(BaseModel):
    """Partial update of an Airtable widget's protected configuration.

    Every field is optional; only the ones actually present in the request
    body are applied (the router reads `model_fields_set`), so a caller can
    change one setting without resending the others — which matters because
    the client can never read the PAT back to resend it.

    `pat` is three-way: omit it (or send `""`) to preserve the stored token,
    send a non-empty string to replace it, or send an explicit `null` to
    clear it.

    `personalizeColumn` / `programFilterColumn` hold a field name or, once
    the widget saves by ID (plan_airtable_field_ids F9), a field ID; both are
    plain strings here. `fieldNames` (server-only) and `field_names`
    (read-only) are not accepted: `extra="forbid"` rejects them with a 422.
    """

    model_config = ConfigDict(extra="forbid")

    sourceUrl: str | None = None
    pat: str | None = None
    personalizeEnabled: bool | None = None
    personalizeColumn: str | None = None
    # Program filter (plan_airtable_program_filter_2026-11-25.md §4.1, D9).
    # Saving it ON with no field (in this request or already stored) is a
    # 400 and nothing in this request is written.
    programFilterEnabled: bool | None = None
    programFilterColumn: str | None = None
    access_control: dict[str, Any] | None = None


# ── Helpers ────────────────────────────────────────────────────────────
class _TypedAirtableRecord(BaseModel):
    """
    Base class for typed Airtable record models.

    All declared fields are optional so endpoints can project a subset.
    Field aliases match the original Airtable field names (which often
    contain spaces and special characters).  Unknown fields are kept
    under ``extra`` to remain forward compatible.
    """

    model_config = ConfigDict(
        populate_by_name=True,
        extra="allow",
    )

    id: str


class AmountSumResponse(BaseModel):
    """Response model for endpoints returning a single amount sum."""
    total: float = Field(description="Sum of the Amount field for matched records.")
    record_count: int = Field(description="Number of records included in the sum.")


class UniqueAccountsResponse(BaseModel):
    """Response model for the unique-accounts endpoint."""
    unique_accounts: int = Field(
        description="Number of distinct values in the Account Name field."
    )
    record_count: int = Field(description="Number of records considered.")


class DistributionItem(BaseModel):
    """Single bucket of an Opportunity Record Type distribution."""
    value: str = Field(description="The Opportunity Record Type value.")
    count: int = Field(description="How many records carry this value.")
    percentage: float = Field(
        description="Percentage of records with this value (0-100)."
    )


class DistributionResponse(BaseModel):
    """Distribution of values for the Opportunity Record Type field."""
    total_records: int
    distribution: list[DistributionItem]


class YearlyAmountItem(BaseModel):
    """Aggregated Amount for a given Fiscal Year."""
    fiscal_year: str = Field(description="The Fiscal Year bucket (as a string).")
    total: float = Field(description="Sum of the Amount field for that year.")
    percentage: float = Field(
        description="Percentage of this year's total over the grand total (0-100)."
    )


class YearlyAmountResponse(BaseModel):
    """Response model for the sum-amount-over-years endpoint."""
    grand_total: float
    years: list[YearlyAmountItem]


class OppRecTypeAmountItem(BaseModel):
    """Aggregated Amount for a given Opportunity Record Type."""
    opportunity_rec_type: str = Field(
        description="The Opportunity Record Type bucket (as a string)."
    )
    total: float = Field(
        description="Sum of the Amount field for that Opportunity Record Type."
    )
    percentage: float = Field(
        description=(
            "Percentage of this Opportunity Record Type's total over the "
            "grand total (0-100)."
        )
    )


class OppRecTypeAmountResponse(BaseModel):
    """Response model for the sum-amount-by-opportunity-rec-type endpoint."""
    grand_total: float
    opportunity_rec_types: list[OppRecTypeAmountItem]


# ── Fund & Program Tracker schemas ─────────────────────────────────────
class CountResponse(BaseModel):
    """Generic count response."""
    count: int


class DateRangeFilter(BaseModel):
    """
    A single date filter object.

    Any subset of ``eq_date``, ``lt_date``, ``gt_date`` may be provided
    (ISO ``YYYY-MM-DD``).  Within the object the three predicates are
    combined with OR.
    """
    eq_date: str | None = Field(
        default=None, description="Field equals this ISO date (YYYY-MM-DD)."
    )
    lt_date: str | None = Field(
        default=None, description="Field strictly before this ISO date."
    )
    gt_date: str | None = Field(
        default=None, description="Field strictly after this ISO date."
    )


class IdNameItem(BaseModel):
    """A linked-record reference resolved with its display name."""
    id: str
    name: str | None = None


class AirtableUserIdResponse(BaseModel):
    """Response of the airtable-user-id lookup endpoint."""
    id: str | None = Field(
        default=None,
        description="Airtable user id matching the email, or null if unknown.",
    )
    email: str | None = None
    name: str | None = None


class ActiveProgramItem(BaseModel):
    """An active program with its lead/fellow assignment."""
    id: str
    name: str | None = Field(default=None, alias="Name")
    program_lead_fellow: Any = Field(default=None, alias="Program Lead/Fellow")

    model_config = ConfigDict(populate_by_name=True)


class PersonContactItem(BaseModel):
    """A person identified by first name, last name and work email."""
    first_name: str | None = Field(default=None, alias="First Name")
    last_name: str | None = Field(default=None, alias="Last Name")
    work_email: str | None = Field(default=None, alias="Work Email")
    office_location: str | None = Field(default=None, alias="Office Location")
    programs: list[str] = Field(
        default_factory=list,
        alias="Program Names",
        description=(
            "Program names resolved from the Users table's 'Program Names' "
            "lookup field, split into individual values."
        ),
    )

    model_config = ConfigDict(populate_by_name=True)


# ── Generic per-record partial update ─────────────────────────────────
class RecordFieldsUpdate(BaseModel):
    """Generic partial update payload for a typed Airtable record.

    The ``fields`` dictionary keys are the Airtable column names (which
    match the alias of the corresponding field on the table's typed
    record model — e.g. ``"Name"``, ``"Status"``,
    ``"Focus Area(s)"``). Values follow Airtable's expected types
    (string, number, bool, list of strings for multi-select / linked
    records, etc.). ``typecast=True`` is used server-side so single-
    select / multi-select string values are accepted as-is.

    Only the fields included in this dictionary are updated; omitted
    fields are left untouched. Set a key to ``null`` to clear the field.
    """

    model_config = ConfigDict(extra="forbid")

    fields: dict[str, Any] = Field(
        description=(
            "Map of Airtable field name → new value. "
            "Must contain at least one entry."
        ),
        min_length=1,
    )


# ══════════════════════════════════════════════════════════════════════
#   Per-table typed record models
# ══════════════════════════════════════════════════════════════════════

# ── Master List of Funds & Subprograms ─────────────────────────────────
class DeliverableItem(BaseModel):
    """A resolved Deliverables row, embedded inside a Master List record when
    its 'Upcoming Deliverables' lookup field is requested. Carries the full
    set of fields from the Deliverables table (record id plus all columns)."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    id: str = Field(description="Airtable record id in the Deliverables table.")


class ButtonFieldValue(BaseModel):
    """Value of an Airtable 'Button' field configured to open a URL.

    Airtable returns such fields as ``{"label": ..., "url": ...}``. Only
    buttons that open a URL are returned by the API; buttons that run an
    automation/extension are omitted. ``url`` may be ``null`` when the
    button's URL formula resolves to an empty value.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    label: str | None = Field(default=None, description="The button's label.")
    url: str | None = Field(default=None, description="The URL the button opens.")


class MasterListFundsAndSubprogramsRecord(_TypedAirtableRecord):
    name: str | None = Field(default=None, alias="Name")
    fundraising_stage: list[str] | None = Field(default=None, alias="Fundraising Stage")
    status: str | None = Field(default=None, alias="Fund Status")
    official_fund_or_program_name: str | None = Field(
        default=None, alias="Official Fund or Program Name"
    )
    initiative_type: str | None = Field(default=None, alias="Initiative Type")
    focus_areas: list[str] | None = Field(default=None, alias="Focus Area(s)")
    program_summary: str | None = Field(default=None, alias="Program Summary")
    internal_notes: str | None = Field(default=None, alias="Internal Notes")
    program_lead_fellow: Any = Field(default=None, alias="Program Lead/Fellow")
    program_lead_email: str | None = Field(default=None, alias="Program Lead Email")
    scoping_proposal_fund_overview: Any = Field(
        default=None, alias="Scoping Proposal / Fund Overview"
    )
    status_of_program: list[str] | None = Field(default=None, alias="Status of Program")
    summary_of_conversation: str | None = Field(
        default=None, alias="Summary of Conversation"
    )
    amount: float | None = Field(default=None, alias="Amount")
    onboarding_notes: str | None = Field(default=None, alias="Onboarding Notes")
    internal_intake_doc: Any = Field(default=None, alias="Internal/Intake Doc")
    cluster: list[str] | None = Field(default=None, alias="Cluster Name")
    onboarding_hours: str | None = Field(default=None, alias="Onboarding hours")
    ongoing_hours: str | None = Field(default=None, alias="Ongoing hours")
    biggest_needs: str | None = Field(default=None, alias="Biggest needs?")
    add_to_new_shareable_doc: bool | None = Field(
        default=None, alias="Add to New Shareable Doc"
    )
    can_we_talk_about_it_publicly: bool | None = Field(
        default=None, alias="Can we talk about it publicly"
    )
    website: str | None = Field(default=None, alias="Website")
    has_attachments: bool | None = Field(default=None, alias="Has Attachments")
    summary_document_concept_note: Any = Field(
        default=None, alias="Summary Document / Concept Note"
    )
    deliverables: list[str] | None = Field(
        default=None,
        alias="Deliverable Name (from Awarded Opportunities with Designations)",
    )
    deliverable_due_date: list[str] | None = Field(
        default=None, alias="Deliverable Due Date"
    )
    upcoming_deliverables: list[DeliverableItem] | None = Field(
        default=None,
        alias="Upcoming Deliverables",
        description=(
            "Resolved Deliverables rows. This lookup field carries raw linked "
            "Deliverables record ids in Airtable; they are resolved server-side "
            "into the full Deliverables records (all fields)."
        ),
    )
    update_funding_documents: ButtonFieldValue | None = Field(
        default=None,
        alias="Update Fund Information & Funding Documents",
        description=(
            "Airtable 'Button' field that opens a URL. Returned as "
            "{label, url}; present only when the button opens a URL."
        ),
    )


# ── Glossary ───────────────────────────────────────────────────────────
class GlossaryRecord(_TypedAirtableRecord):
    column: str | None = Field(default=None, alias="Column")
    term: str | None = Field(default=None, alias="Term")
    definition: str | None = Field(default=None, alias="Definition")


# ── Org Friends ────────────────────────────────────────────────────────
class OrgFriendsRecord(_TypedAirtableRecord):
    name_of_proposal: str | None = Field(default=None, alias="Name of Proposal")
    name_of_org: str | None = Field(default=None, alias="Name of Org (if applicable)")
    paragraph_summary: str | None = Field(default=None, alias="Paragraph Summary")
    issue_areas: list[str] | None = Field(default=None, alias="Issue Area(s)")
    submitter: Any = Field(default=None, alias="Submitter")
    unique_insight: str | None = Field(
        default=None,
        alias="What's the unique insight from this proposal? What makes it clever?*",
    )
    level_of_conviction: list[str] | None = Field(
        default=None, alias="Level of Conviction"
    )
    proposal: Any = Field(default=None, alias="Proposal")
    additional_attachments: Any = Field(default=None, alias="Additional Attachments")
    lead_contact: str | None = Field(default=None, alias="Lead Contact")
    lead_contact_email: str | None = Field(default=None, alias="Lead contact email")
    location: str | None = Field(default=None, alias="Location")
    latest_update: str | None = Field(default=None, alias="Latest update")


# ── Awarded Opportunities ──────────────────────────────────────────────
class MasterListLookupItem(BaseModel):
    """Resolved Master List of Funds & Subprograms entry, embedded inside an
    Awarded Opportunity row when its lookup field is requested."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    id: str = Field(description="Airtable record id in the Master List table.")
    official_fund_or_program_name: str | None = Field(
        default=None, alias="Name"
    )
    initiative_type: str | None = Field(default=None, alias="Initiative Type")
    focus_areas: list[str] | None = Field(default=None, alias="Focus Area(s)")
    program_lead_fellow: Any = Field(default=None, alias="Program Lead/Fellow")
    status: str | None = Field(default=None, alias="Fund Status")
    program_summary: str | None = Field(default=None, alias="Program Summary")
    internal_notes: str | None = Field(default=None, alias="Internal Notes")
    can_we_talk_about_it_publicly: bool | None = Field(
        default=None, alias="Can we talk about it publicly"
    )
    last_updated: str | None = Field(default=None, alias="Last Updated")
    scoping_proposal_fund_overview: str | None = Field(
        default=None, alias="Scoping Proposal / Fund Overview"
    )
    summary_document_concept_note: str | None = Field(
        default=None, alias="Summary Document / Concept Note"
    )
    website: str | None = Field(default=None, alias="Website")
    checkin_history: Any = Field(default=None, alias="Check-In History")
    technical_document_deep_dive: str | None = Field(
        default=None, alias="Technical Document / Deep Dive"
    )


class AwardedOpportunityRecord(_TypedAirtableRecord):
    """An Awarded Opportunity row. The Master List lookup field is enriched
    server-side: instead of a list of raw record IDs, it carries the resolved
    Master List entries (subset of fields)."""

    master_list_funds_subprograms: list[MasterListLookupItem] | None = Field(
        default=None,
        alias="Master List of Funds & Sub-Programs (from Linked Gift Designation)",
    )


# ── Funders ────────────────────────────────────────────────────────────
class FundersRecord(_TypedAirtableRecord):
    opportunity_name: str | None = Field(default=None, alias="Opportunity Name")
    close_date: str | None = Field(default=None, alias="Close Date")
    gift_designation_name: str | None = Field(
        default=None, alias="Gift Designation: Name"
    )
    stage: str | None = Field(default=None, alias="Stage")
    account_name: str | None = Field(default=None, alias="Account Name: Account Name")


# ── Shareable Docs ─────────────────────────────────────────────────────
class ShareableDocsRecord(_TypedAirtableRecord):
    programs: list[MasterListFundsAndSubprogramsRecord] | None = Field(
        default=None,
        alias="Programs",
        description=(
            "Linked Master List of Funds & Sub-Programs rows. Resolved "
            "server-side from the raw linked-record ids."
        ),
    )
    document: str | None = Field(
        default=None, alias="Document", description="URL to the document."
    )
    created: str | None = Field(
        default=None, alias="Created", description="ISO date-time."
    )


# ── Doc Titles ─────────────────────────────────────────────────────────
class DocTitleRecord(_TypedAirtableRecord):
    new_doc_title: str | None = Field(default=None, alias="NEW DOC TITLE")
    notes: str | None = Field(default=None, alias="Notes")


# ── Partnerships Fundraising ───────────────────────────────────────────
class GrantAppResourceRecord(BaseModel):
    """A row from the Grant Application Resources table.

    Unlike most other typed Airtable records, the canonical ``id`` here is
    the table's autonumber ``Id`` field. The Airtable record id is
    returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(
        default=None,
        alias="Document URL",
        description=(
            "URL to the document. May be null when 'Document' does not "
            "refer to an actual document."
        ),
    )
    notes: str | None = Field(default=None, alias="Notes")
    entity: str | None = Field(
        default=None, alias="Entity", description="Single-select value."
    )
    tabs: list[str] | None = Field(
        default=None, alias="Tabs", description="Multi-select values."
    )


class GrantAppResourceCreate(BaseModel):
    """Payload to create a Grant Application Resources record.

    ``document`` is required; other fields are optional.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    document: str = Field(..., alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")
    notes: str | None = Field(default=None, alias="Notes")
    entity: str | None = Field(
        default=None, alias="Entity", description="Single-select value."
    )
    tabs: list[str] | None = Field(
        default=None, alias="Tabs", description="Multi-select values."
    )


class GrantAppResourceUpdate(BaseModel):
    """Partial update payload for a Grant Application Resources record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")
    notes: str | None = Field(default=None, alias="Notes")
    entity: str | None = Field(default=None, alias="Entity")
    tabs: list[str] | None = Field(default=None, alias="Tabs")


# ── Finance Links ──────────────────────────────────────────────────────
class FinanceLinkRecord(BaseModel):
    """A row from the Finance Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(
        default=None,
        alias="Document URL",
        description="URL to the document.",
    )


class FinanceLinkUpdate(BaseModel):
    """Partial update payload for a Finance Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")


# ── Office Spaces ──────────────────────────────────────────────────────
class OfficeSpaceRecord(BaseModel):
    """A row from the Office Spaces table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    branch: str | None = Field(default=None, alias="Branch")
    address: str | None = Field(default=None, alias="Address")
    details: str | None = Field(default=None, alias="Details")


class OfficeSpaceCreate(BaseModel):
    """Payload to create a new Office Spaces record."""

    model_config = ConfigDict(extra="forbid")

    branch: str = Field(description="Branch name (required).")
    address: str = Field(description="Office address (required).")
    details: str | None = Field(
        default=None, description="Optional free-form details about the office."
    )


class OfficeSpaceUpdate(BaseModel):
    """Partial update payload for an Office Spaces record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(extra="forbid")

    branch: str | None = None
    address: str | None = None
    details: str | None = None


# ── Google Docs Tabs ───────────────────────────────────────────────────
class GoogleDocsTabRecord(BaseModel):
    """A row from the Google Docs Tabs table."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    ui_page: str | None = Field(default=None, alias="UI Page")
    document_id: str | None = Field(default=None, alias="Document Id")
    tab_id: str | None = Field(default=None, alias="Tab Id")


# ── Meeting Cadence ────────────────────────────────────────────────────
class MeetingCadenceRecord(_TypedAirtableRecord):
    """A row from the Meeting Cadence table."""

    meeting_title: str | None = Field(default=None, alias="Meeting Title")
    description: str | None = Field(default=None, alias="Description")
    attachment_url: str | None = Field(
        default=None,
        alias="Attachment URL",
        description="Optional URL to an attachment for this meeting.",
    )


# ── Useful Links ───────────────────────────────────────────────────────
class UsefulLinkRecord(_TypedAirtableRecord):
    """A row from the Useful Links table."""

    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")
    description: str | None = Field(default=None, alias="Description")


# ── HR & Benefits ──────────────────────────────────────────────────────
class HrAndBenefitsRecord(_TypedAirtableRecord):
    """A row from the HR & Benefits table."""

    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")
    description: str | None = Field(default=None, alias="Description")


# ── General Fundraising Resources ──────────────────────────────────────
class GeneralFundraisingResourceRecord(_TypedAirtableRecord):
    """A row from the General Fundraising Resources table."""

    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")


# ── Partnerships Links ─────────────────────────────────────────────────
class PartnershipsLinkRecord(BaseModel):
    """A row from the Partnerships Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    text: str | None = Field(default=None, alias="Text")
    link: str | None = Field(default=None, alias="Link")
    category: str | None = Field(default=None, alias="Category")
    type: str | None = Field(default=None, alias="Type")


class PartnershipsLinkUpdate(BaseModel):
    """Partial update payload for a Partnerships Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    text: str | None = Field(default=None, alias="Text")
    link: str | None = Field(default=None, alias="Link")
    category: str | None = Field(default=None, alias="Category")
    type: str | None = Field(default=None, alias="Type")


class PartnershipsLinkCreate(BaseModel):
    """Payload to create a Partnerships Links record.

    ``text`` and ``link`` are required; ``category`` and ``type`` are
    optional.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    text: str = Field(..., alias="Text")
    link: str = Field(..., alias="Link")
    category: str | None = Field(default=None, alias="Category")
    type: str | None = Field(default=None, alias="Type")


# ── Policy Links ───────────────────────────────────────────────────────
class PolicyLinkRecord(BaseModel):
    """A row from the Policy Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    text: str | None = Field(default=None, alias="Text")
    url: str | None = Field(default=None, alias="URL")


class PolicyLinkCreate(BaseModel):
    """Payload to create a Policy Links record."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    text: str = Field(..., alias="Text")
    url: str = Field(..., alias="URL")


class PolicyLinkUpdate(BaseModel):
    """Partial update payload for a Policy Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    text: str | None = Field(default=None, alias="Text")
    url: str | None = Field(default=None, alias="URL")


# ── Events Quick Links ─────────────────────────────────────────────────
class EventsQuickLinkRecord(BaseModel):
    """A row from the Events Quick Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    title: str | None = Field(default=None, alias="Title")
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    type: str | None = Field(
        default=None,
        alias="Type",
        description="Single-select indicating whether the link is a 'URL' or 'Email'.",
    )
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


class EventsQuickLinkUpdate(BaseModel):
    """Partial update payload for an Events Quick Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str | None = Field(default=None, alias="Title")
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    type: str | None = Field(default=None, alias="Type")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


class EventsQuickLinkCreate(BaseModel):
    """Payload to create an Events Quick Links record.

    ``type`` is the single-select that determines which of ``url`` or
    ``email`` carries the actual link value. Either ``url`` or ``email``
    may be omitted depending on ``type``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str = Field(..., alias="Title")
    anchor_text: str = Field(..., alias="Anchor Text")
    type: str = Field(..., alias="Type", description="'URL' or 'Email'.")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


# ── Finance Quick Links ────────────────────────────────────────────────
class FinanceQuickLinkRecord(BaseModel):
    """A row from the Finance Quick Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    url: str | None = Field(default=None, alias="URL")
    entity: str | None = Field(
        default=None,
        alias="Entity",
        description="Single-select value (e.g. 'UK', 'US', 'All').",
    )
    tabs: list[str] | None = Field(
        default=None,
        alias="Tabs",
        description=(
            "Multi-select values (e.g. 'Application Pack', 'Approvals', "
            "'US Fed Gov\u2019t Applications')."
        ),
    )


class FinanceQuickLinkCreate(BaseModel):
    """Payload to create a Finance Quick Links record."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str = Field(..., alias="Anchor Text")
    url: str = Field(..., alias="URL")
    entity: str | None = Field(
        default=None,
        alias="Entity",
        description="Single-select value (e.g. 'UK', 'US', 'All').",
    )
    tabs: list[str] | None = Field(
        default=None,
        alias="Tabs",
        description="Multi-select values.",
    )


class FinanceQuickLinkUpdate(BaseModel):
    """Partial update payload for a Finance Quick Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    url: str | None = Field(default=None, alias="URL")
    entity: str | None = Field(default=None, alias="Entity")
    tabs: list[str] | None = Field(default=None, alias="Tabs")


# ── Comms Quick Links ──────────────────────────────────
class CommsQuickLinkRecord(BaseModel):
    """A row from the Comms Quick Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    type: str | None = Field(
        default=None,
        alias="Type",
        description="Single-select value indicating the link kind.",
    )
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


class CommsQuickLinkCreate(BaseModel):
    """Payload to create a Comms Quick Links record.

    ``anchor_text`` is required; ``type``, ``url`` and ``email`` are
    optional depending on the kind of link.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str = Field(..., alias="Anchor Text")
    type: str | None = Field(default=None, alias="Type")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


class CommsQuickLinkUpdate(BaseModel):
    """Partial update payload for a Comms Quick Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    type: str | None = Field(default=None, alias="Type")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


# ── HR Quick Links ─────────────────────────────────────
class HrQuickLinkRecord(BaseModel):
    """A row from the HR Quick Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    type: str | None = Field(
        default=None,
        alias="Type",
        description="Single-select value indicating the link kind.",
    )
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


class HrQuickLinkCreate(BaseModel):
    """Payload to create an HR Quick Links record.

    ``anchor_text`` is required; ``type``, ``url`` and ``email`` are
    optional depending on the kind of link.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str = Field(..., alias="Anchor Text")
    type: str | None = Field(default=None, alias="Type")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


class HrQuickLinkUpdate(BaseModel):
    """Partial update payload for an HR Quick Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    type: str | None = Field(default=None, alias="Type")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")


# ── RenPhil Due Diligence Links ────────────────────────────────────────
class RenphilDueDiligenceLinkRecord(BaseModel):
    """A row from the RenPhil Due Diligence Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    url: str | None = Field(default=None, alias="URL")
    entity: str | None = Field(
        default=None,
        alias="Entity",
        description="Single-select value (e.g. 'UK', 'US', 'All').",
    )
    tabs: list[str] | None = Field(
        default=None,
        alias="Tabs",
        description=(
            "Multi-select values (e.g. 'Application Pack', 'Approvals', "
            "'US Fed Gov\u2019t Applications')."
        ),
    )


class RenphilDueDiligenceLinkCreate(BaseModel):
    """Payload to create a RenPhil Due Diligence Links record."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str = Field(..., alias="Anchor Text")
    url: str = Field(..., alias="URL")
    entity: str | None = Field(
        default=None,
        alias="Entity",
        description="Single-select value (e.g. 'UK', 'US', 'All').",
    )
    tabs: list[str] | None = Field(
        default=None,
        alias="Tabs",
        description="Multi-select values.",
    )


class RenphilDueDiligenceLinkUpdate(BaseModel):
    """Partial update payload for a RenPhil Due Diligence Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    url: str | None = Field(default=None, alias="URL")
    entity: str | None = Field(default=None, alias="Entity")
    tabs: list[str] | None = Field(default=None, alias="Tabs")


# ── Board Member List ──────────────────────────────────────────────────
class BoardMemberRecord(BaseModel):
    """A row from the Board Member List table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    title: str | None = Field(default=None, alias="Title")
    full_name: str | None = Field(default=None, alias="Full Name")
    role: str | None = Field(default=None, alias="Role")
    organization: str | None = Field(default=None, alias="Organization")
    contact: str | None = Field(
        default=None, alias="Contact", description="Email address."
    )
    entity: str | None = Field(
        default=None, alias="Entity", description="Single-select value."
    )
    tabs: list[str] | None = Field(
        default=None, alias="Tabs", description="Multi-select values."
    )


class BoardMemberCreate(BaseModel):
    """Payload to create a Board Member List record.

    Only ``full_name`` and ``contact`` are required.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    full_name: str = Field(..., alias="Full Name")
    contact: str = Field(..., alias="Contact", description="Email address.")
    title: str | None = Field(default=None, alias="Title")
    role: str | None = Field(default=None, alias="Role")
    organization: str | None = Field(default=None, alias="Organization")
    entity: str | None = Field(
        default=None, alias="Entity", description="Single-select value."
    )
    tabs: list[str] | None = Field(
        default=None, alias="Tabs", description="Multi-select values."
    )


class BoardMemberUpdate(BaseModel):
    """Partial update payload for a Board Member List record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str | None = Field(default=None, alias="Title")
    full_name: str | None = Field(default=None, alias="Full Name")
    role: str | None = Field(default=None, alias="Role")
    organization: str | None = Field(default=None, alias="Organization")
    contact: str | None = Field(default=None, alias="Contact")
    entity: str | None = Field(default=None, alias="Entity")
    tabs: list[str] | None = Field(default=None, alias="Tabs")


# ── Organization Info ──────────────────────────────────────────────────
class OrganizationInfoRecord(BaseModel):
    """A row from the Organization Info table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    title: str | None = Field(default=None, alias="Title")
    content: str | None = Field(default=None, alias="Content")
    entity: str | None = Field(
        default=None, alias="Entity", description="Single-select value."
    )
    tabs: list[str] | None = Field(
        default=None, alias="Tabs", description="Multi-select values."
    )


class OrganizationInfoCreate(BaseModel):
    """Payload to create an Organization Info record.

    ``title`` and ``content`` are required; ``entity`` and ``tabs`` are
    optional.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str = Field(..., alias="Title")
    content: str = Field(..., alias="Content")
    entity: str | None = Field(
        default=None, alias="Entity", description="Single-select value."
    )
    tabs: list[str] | None = Field(
        default=None, alias="Tabs", description="Multi-select values."
    )


class OrganizationInfoUpdate(BaseModel):
    """Partial update payload for an Organization Info record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set a field explicitly to ``null`` to
    clear it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    title: str | None = Field(default=None, alias="Title")
    content: str | None = Field(default=None, alias="Content")
    entity: str | None = Field(default=None, alias="Entity")
    tabs: list[str] | None = Field(default=None, alias="Tabs")


# ── Onboarding ─────────────────────────────────────────────────────────
class OnboardingLinkRecord(_TypedAirtableRecord):
    """A row from the Onboarding table."""

    document: str | None = Field(default=None, alias="Document")
    document_url: str | None = Field(default=None, alias="Document URL")
    notes: str | None = Field(default=None, alias="Notes")


# ── Onboarding Calls ───────────────────────────────────────────────────
class OnboardingCallRecord(_TypedAirtableRecord):
    """A row from the Onboarding Calls table."""

    date: str | None = Field(
        default=None, alias="Date", description="ISO date (YYYY-MM-DD)."
    )
    notes: str | None = Field(default=None, alias="Notes")


# ── Quick Links ────────────────────────────────────────────────────────
class QuickLinkRecord(BaseModel):
    """A row from the Quick Links table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``. ``action``
    is sourced from the Airtable lookup field that pulls the action text
    from the linked Quick Actions record.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    anchor_text: str | None = Field(default=None, alias="Anchor Text")
    url: str | None = Field(default=None, alias="URL")
    email: str | None = Field(default=None, alias="Email")
    action: str | None = Field(
        default=None,
        alias="Action",
        description="Action text resolved from the linked Quick Actions record.",
    )

    @field_validator("action", mode="before")
    @classmethod
    def _unwrap_action(cls, value: Any) -> Any:
        # 'Action' is an Airtable lookup field, which returns its value
        # as a single-element list. Unwrap to a scalar for clients.
        if isinstance(value, list):
            return value[0] if value else None
        return value


class QuickLinkCreate(BaseModel):
    """Payload to create a new Quick Links record.

    Provide exactly one of:

    * ``action`` — action text; upserted into the Quick Actions table
      (created if it does not already exist) and linked to this row.
    * ``quick_action_id`` — the autonumber 'Id' of an existing Quick
      Action to link to directly (no upsert).
    """

    model_config = ConfigDict(extra="forbid")

    anchor_text: str = Field(description="Display text for the link.")
    action: str | None = Field(
        default=None,
        description=(
            "Action text. Will be created in the Quick Actions table if it "
            "does not already exist, then linked to this Quick Links row. "
            "Mutually exclusive with 'quick_action_id'."
        ),
    )
    quick_action_id: int | None = Field(
        default=None,
        description=(
            "Autonumber 'Id' of an existing Quick Action to link to. "
            "Mutually exclusive with 'action'."
        ),
    )
    url: str | None = Field(
        default=None, description="Optional URL the link points to."
    )
    email: str | None = Field(
        default=None, description="Optional email address associated with the link."
    )

    @model_validator(mode="after")
    def _require_exactly_one_action_ref(self) -> "QuickLinkCreate":
        has_action = bool(self.action and self.action.strip())
        has_id = self.quick_action_id is not None
        if has_action == has_id:
            raise ValueError(
                "Provide exactly one of 'action' or 'quick_action_id'."
            )
        return self


class QuickLinkUpdate(BaseModel):
    """Partial update payload for a Quick Links record.

    Any subset of fields may be provided. Fields not included in the
    payload are left untouched. Set ``url`` or ``email`` to ``null`` to
    clear them. If ``action`` is provided, the value is upserted into
    the Quick Actions table and the link is updated.
    """

    model_config = ConfigDict(extra="forbid")

    anchor_text: str | None = None
    url: str | None = None
    email: str | None = None
    action: str | None = None


# ── Quick Actions ───────────────────────────────────────
class QuickActionRecord(BaseModel):
    """A row from the Quick Actions table.

    The canonical ``id`` here is the table's autonumber ``Id`` field. The
    Airtable record id is returned separately as ``record_id``.
    """

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    record_id: str = Field(description="Airtable record id (e.g. 'rec...').")
    id: int | None = Field(
        default=None,
        alias="Id",
        description="Autonumber 'Id' value from the Airtable table.",
    )
    action: str | None = Field(default=None, alias="Action")


class QuickActionCreate(BaseModel):
    """Payload to create a new Quick Actions record."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action: str = Field(..., alias="Action", description="The action text.")


class QuickActionUpdate(BaseModel):
    """Partial update payload for a Quick Actions record.

    ``action`` is the only editable field; it must be provided.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    action: str = Field(..., alias="Action", description="The new action text.")


# ── Clusters ───────────────────────────────────────────────────────────
class ClusterRecord(BaseModel):
    """A cluster reference resolved with its display name."""

    model_config = ConfigDict(populate_by_name=True)

    record_id: str = Field(description="Airtable record id of the cluster.")
    name: str | None = Field(default=None, alias="Name")


# ── Onboarding Checklist ──────────────────────────────────────────────
class OnboardingChecklistRecord(_TypedAirtableRecord):
    """An Onboarding Checklist row with its linked Master List rows expanded."""

    master_list_funds_subprograms: list[MasterListFundsAndSubprogramsRecord] | None = (
        Field(default=None, alias="Master List of Funds & Sub-Programs")
    )


# ── Check-In Reporting Periods ─────────────────────────────────────────
class CheckinReportingPeriodRecord(BaseModel):
    """A check-in reporting period reference resolved with its Period value."""

    model_config = ConfigDict(populate_by_name=True)

    record_id: str = Field(description="Airtable record id of the period.")
    period: str | None = Field(default=None, alias="Period")


# ── Funds & Programs Monthly Check-In ──────────────────────────────────
class MonthlyCheckinRecord(_TypedAirtableRecord):
    name: str | None = Field(default=None, alias="Name")
    status: str | None = Field(default=None, alias="Status")
    big_wins_and_updates: str | None = Field(
        default=None, alias="Big Wins & Updates"
    )
    upcoming_operational_needs: str | None = Field(
        default=None, alias="Upcoming operational needs"
    )
    flag_for_discussion: bool | None = Field(
        default=None, alias="Flag for Discussion?"
    )
    report_complete: bool | None = Field(default=None, alias="Report Complete?")
    reporting_lead: Any = Field(default=None, alias="Reporting Lead")
    followup_indicated: str | None = Field(default=None, alias="Followup Indicated")
    program_name: Any = Field(default=None, alias="Program Name")
    phase_status_from_program_name: Any = Field(
        default=None, alias="Phase/Status (from Program Name)"
    )
    any_req_followup_complete: bool | None = Field(
        default=None, alias="Any Req. Followup Complete?"
    )
    followup_notes: str | None = Field(default=None, alias="Followup Notes")
    timeline: str | None = Field(default=None, alias="Timeline")
    submission_extension: bool | None = Field(
        default=None, alias="Submission Extension"
    )
    old_to_discuss_with_program_team: str | None = Field(
        default=None, alias="[OLD] To discuss with Program Team"
    )
    old_operational_needs_and_activities: str | None = Field(
        default=None, alias="[OLD] Operational Needs & Activities (6 mo. Outlook)"
    )


# ── Announcements ──────────────────────────────────────────────────────
class AnnouncementCreate(BaseModel):
    """Payload to create an announcement.

    Stored in the Announcements table with Status defaulted to ``Drafted``.
    """

    title: str = Field(description="Announcement title.")
    content: str = Field(description="Announcement body / content.")
    author_email: str = Field(description="Email of the announcement author.")
    category: list[str] = Field(
        description="One or more category values (multi-select)."
    )
    attachments: list[str] | None = Field(
        default=None,
        description="Optional list of attachment URLs.",
    )
    priority: str = Field(description="Priority single-select value.")
    publish_time: datetime = Field(description="When the announcement publishes.")
    expiration_time: datetime = Field(description="When the announcement expires.")


class AnnouncementUpdate(BaseModel):
    """Partial update payload for an announcement.

    Any subset of fields may be provided. Fields left unset are not touched.
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    content: str | None = None
    author_email: str | None = None
    category: list[str] | None = None
    attachments: list[str] | None = None
    reviewer_comments: str | None = None
    priority: str | None = None
    approved: bool | None = None
    approved_by: str | None = Field(
        default=None,
        description=(
            "Email of the user approving the announcement. Required "
            "when 'approved' is provided; must be omitted otherwise."
        ),
    )
    status: str | None = None
    publish_time: datetime | None = None
    expiration_time: datetime | None = None

    @model_validator(mode="after")
    def _check_approved_by(self) -> "AnnouncementUpdate":
        ack_set = "approved" in self.model_fields_set
        ack_by_set = "approved_by" in self.model_fields_set
        if ack_set and not ack_by_set:
            raise ValueError(
                "'approved_by' is required when 'approved' is provided."
            )
        if ack_by_set and not ack_set:
            raise ValueError(
                "'approved_by' may only be set together with 'approved'."
            )
        return self


class AnnouncementRecord(_TypedAirtableRecord):
    """An announcement record as returned to clients."""

    announcement_id: Any = Field(default=None, alias="Id")
    title: str | None = Field(default=None, alias="Title")
    content: str | None = Field(default=None, alias="Content")
    author_email: str | None = Field(default=None, alias="Author Email")
    category: list[str] | None = Field(default=None, alias="Category")
    attachments: Any = Field(default=None, alias="Attachments")
    reviewer_comments: str | None = Field(default=None, alias="Reviewer Comments")
    priority: str | None = Field(default=None, alias="Priority")
    approved: bool | None = Field(default=None, alias="Approved")
    approved_by: str | None = Field(default=None, alias="Approved By")
    status: str | None = Field(default=None, alias="Status")
    publish_time: str | None = Field(default=None, alias="Publish Time")
    expiration_time: str | None = Field(default=None, alias="Expiration Time")

    @field_validator("category", mode="before")
    @classmethod
    def _coerce_category(cls, value: Any) -> Any:
        if value is None or isinstance(value, list):
            return value
        return [value]


# ── Feedbacks ──────────────────────────────────────────────────────────
class FeedbackCreate(BaseModel):
    """Payload to submit a new piece of user feedback.

    ``from_email`` is accepted only for backward compatibility with the
    existing floating feedback widget. The authenticated backend user is the
    authority for the Airtable ``From`` field.
    """

    from_email: EmailStr | None = Field(
        default=None,
        description="Deprecated client hint; the server derives From from authentication.",
    )
    message: str = Field(
        min_length=1,
        max_length=2000,
        description="Feedback shortcut plus optional custom comment.",
    )
    source: str | None = Field(default=None, max_length=100)
    impression: Literal["Like", "Dislike"] | None = None
    message_id: str | None = Field(default=None, max_length=128)
    query: str | None = Field(default=None, max_length=12000)
    response: str | None = Field(default=None, max_length=50000)


class FeedbackRecord(_TypedAirtableRecord):
    """A feedback record as returned to clients."""

    feedback_id: Any = Field(default=None, alias="Id")
    from_email: str | None = Field(default=None, alias="From")
    message: str | None = Field(default=None, alias="Message")
    date_time: str | None = Field(default=None, alias="Date & Time")
    source: str | None = Field(default=None, alias="Source")
    impression: str | None = Field(default=None, alias="Impression")
    message_id: str | None = Field(default=None, alias="Message ID")
    query: str | None = Field(default=None, alias="Query")
    response: str | None = Field(default=None, alias="Response")
    environment: str | None = None
    # Resolved / Unresolved; absent until the status columns exist.
    status: str | None = None
    status_updated_at: str | None = None


# ── Access Control ────────────────────────────────────────────────────
class Permission(BaseModel):
    """A permission with its id, name and description."""

    id: str
    name: str | None = None
    description: str | None = None


class Role(BaseModel):
    """A role with its id, name, scope and the permissions it grants."""

    id: str
    name: str | None = None
    scope: str | None = None
    permissions: list[Permission] = Field(default_factory=list)


class RoleCreate(BaseModel):
    """Payload to create a new Role."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Role name.")
    scope: str | None = Field(default=None, description="Optional scope value.")
    permissions: list[str] | None = Field(
        default=None,
        description="Optional list of Permission record IDs to link.",
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("name must be a non-empty string.")
        return value


class RoleUpdate(BaseModel):
    """Payload to update an existing Role.

    All fields are optional. ``name`` and ``scope`` replace the current
    values when provided. ``add_permissions`` / ``remove_permissions``
    incrementally edit the linked Permissions field by Permission record
    IDs. ``permissions`` (if provided) overrides the entire linked list
    and may not be combined with ``add_permissions``/``remove_permissions``.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, description="New role name.")
    scope: str | None = Field(default=None, description="New scope value.")
    permissions: list[str] | None = Field(
        default=None,
        description=(
            "Replace the linked Permissions with this exact list of "
            "Permission record IDs."
        ),
    )
    add_permissions: list[str] | None = Field(
        default=None,
        description="Permission record IDs to add to the linked list.",
    )
    remove_permissions: list[str] | None = Field(
        default=None,
        description="Permission record IDs to remove from the linked list.",
    )

    @model_validator(mode="after")
    def _validate(self) -> "RoleUpdate":
        if (
            self.name is None
            and self.scope is None
            and self.permissions is None
            and not self.add_permissions
            and not self.remove_permissions
        ):
            raise ValueError("At least one field must be provided.")
        if self.permissions is not None and (
            self.add_permissions or self.remove_permissions
        ):
            raise ValueError(
                "'permissions' cannot be combined with "
                "'add_permissions' or 'remove_permissions'."
            )
        return self


# ── Tickets ───────────────────────────────────────────────────────────
TicketStatus = str  # constrained at runtime by validators below
TicketSource = str

_TICKET_STATUS_VALUES = {"Open", "Closed", "Blocked", "In Progress"}
_TICKET_SOURCE_VALUES = {"RenPhil Hub", "Slack", "Email"}


class TicketCreate(BaseModel):
    """Payload to create a new ticket."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="Ticket title.")
    description: str | None = Field(default=None, description="Ticket description.")
    assignee: str = Field(description="Email of the assignee.")
    assigned_by: str = Field(description="Email of the person assigning the ticket.")
    status: str = Field(
        description="One of: Open, Closed, Blocked, In Progress."
    )
    source: str = Field(
        description="One of: RenPhil Hub, Slack, Email."
    )
    created_date: datetime = Field(description="Ticket creation date and time.")
    due_date: datetime = Field(description="Ticket deadline date and time.")
    parent_ticket_id: int | None = Field(
        default=None,
        description=(
            "Optional. The 'Id' (autonumber) of the parent ticket. "
            "Leave empty for a top-level ticket."
        ),
    )

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str) -> str:
        if value not in _TICKET_STATUS_VALUES:
            raise ValueError(
                f"status must be one of {sorted(_TICKET_STATUS_VALUES)}."
            )
        return value

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        if value not in _TICKET_SOURCE_VALUES:
            raise ValueError(
                f"source must be one of {sorted(_TICKET_SOURCE_VALUES)}."
            )
        return value


class TicketUpdate(BaseModel):
    """Partial update payload for a ticket.

    Any subset of the fields below may be provided. ``Last Updated`` and
    ``Last Updated By`` are managed automatically server-side and must not
    be supplied by the client.
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    description: str | None = None
    status: str | None = None
    assignee: str | None = None
    due_date: datetime | None = None
    comments: str | None = None
    parent_ticket_id: int | None = Field(
        default=None,
        description=(
            "Optional. The 'Id' (autonumber) of the parent ticket. "
            "Only admins and the ticket creator (Assigned By) may set this."
        ),
    )

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if value not in _TICKET_STATUS_VALUES:
            raise ValueError(
                f"status must be one of {sorted(_TICKET_STATUS_VALUES)}."
            )
        return value


class TicketRecord(_TypedAirtableRecord):
    """A ticket record as returned to clients."""

    ticket_id: Any = Field(default=None, alias="Id")
    title: str | None = Field(default=None, alias="Title")
    description: str | None = Field(default=None, alias="Description")
    status: str | None = Field(default=None, alias="Status")
    assignee: str | None = Field(default=None, alias="Assignee")
    assigned_by: str | None = Field(default=None, alias="Assigned By")
    source: str | None = Field(default=None, alias="Source")
    created_date: str | None = Field(default=None, alias="Created Date")
    due_date: str | None = Field(default=None, alias="Due Date")
    last_updated: str | None = Field(default=None, alias="Last Updated")
    last_updated_by: str | None = Field(default=None, alias="Last Updated By")
    comments: str | None = Field(default=None, alias="Comments")
    parent_ticket_id: Any = Field(default=None, alias="Parent Ticket Id")

    @field_validator("parent_ticket_id", mode="before")
    @classmethod
    def _unwrap_parent_ticket_id(cls, value: Any) -> Any:
        # 'Parent Ticket Id' is an Airtable lookup field, which returns
        # values as a single-element list. Unwrap to a scalar for clients.
        if isinstance(value, list):
            return value[0] if value else None
        return value


class SlackTicketWebhookPayload(BaseModel):
    """Payload built from the Slack ``/tickets`` slash command to create a ticket.

    ``Source`` is forced to ``"Slack"`` and ``Created Date`` is set
    server-side at the moment the webhook is received.  ``Status`` is
    left empty (Airtable defaults it to ``"Open"``).
    """

    model_config = ConfigDict(extra="forbid")

    assigned_by: str = Field(description="Email of the person assigning the ticket.")
    title: str = Field(description="Ticket title.")
    description: str | None = Field(default=None, description="Ticket description.")
    assignee: str = Field(description="Email of the assignee.")
    due_date: datetime | None = Field(
        default=None, description="Ticket deadline date and time (optional)."
    )


class EmailTicketWebhookPayload(BaseModel):
    """Payload posted by the email-based ticket-assignment integration.

    ``Source`` is forced server-side to ``"Email"``. The ``source`` field
    on this payload is informational only and is not used by the endpoint.
    """

    model_config = ConfigDict(extra="ignore")

    assigned_by: str = Field(
        description="Sender of the ticket-assignment email (may be in "
        "'Name <email@host>' form)."
    )
    email_content: str = Field(
        description="Plain-text body of the email to extract ticket fields from."
    )
    received_by: str | None = Field(
        default=None,
        description="Mailbox that received the assignment email (informational).",
    )
    source: str | None = Field(
        default=None,
        description="Origin of the email integration (informational, unused).",
    )


# ── Users ─────────────────────────────────────────────────────────────
class UserRecord(_TypedAirtableRecord):
    """A user record from the Postgres ``users`` table."""

    name: str | None = Field(default=None, alias="Name")
    first_name: str | None = Field(default=None, alias="First Name")
    last_name: str | None = Field(default=None, alias="Last Name")
    employment_type: list[str] | None = Field(
        default=None, alias="Employment Type"
    )
    for_website: str | None = Field(default=None, alias="for_website")
    status: str | None = Field(default=None, alias="Status")
    is_fellow: bool | None = Field(default=None, alias="is_fellow")
    department: str | None = Field(default=None, alias="Department")
    program: Any = Field(default=None, alias="Program")
    start_date: str | None = Field(default=None, alias="Start Date")
    work_email: str | None = Field(default=None, alias="Work Email")
    personal_email: str | None = Field(default=None, alias="Personal Email")
    position: str | None = Field(default=None, alias="Position")
    dob: str | None = Field(default=None, alias="DOB")
    birthday_shoutout_opt_out: bool | None = Field(
        default=None, alias="birthday_shoutout_opt_out"
    )
    post_on_website: bool | None = Field(
        default=None, alias="post_on_website"
    )
    headshot: str | None = Field(
        default=None,
        alias="Headshot",
        description="URL of the user's headshot image.",
    )
    office_location: str | None = Field(default=None, alias="Office location")
    home_address: str | None = Field(default=None, alias="Home Address")
    bio: str | None = Field(default=None, alias="Bio")
    scope_of_work: str | None = Field(default=None, alias="ScopeofWork")
    new_headshot_bio_to_website: str | None = Field(
        default=None, alias="New Headshot/Bio to Website"
    )
    end_date: str | None = Field(default=None, alias="End Date")
    tech_stack_selections: list[str] | None = Field(
        default=None, alias="Tech Stack Selections"
    )
    add_to_website_date: datetime | None = Field(
        default=None, alias="add_to_website_date"
    )

    @field_validator("employment_type", "tech_stack_selections", mode="before")
    @classmethod
    def _coerce_multi(cls, value: Any) -> Any:
        if value is None or isinstance(value, list):
            return value
        return [value]


class UserUpdate(BaseModel):
    """Partial update payload for a user record.

    Field permissions:
      * Admins may update any field below.
      * The user themselves may update ONLY: ``dob``, ``home_address``,
        and ``personal_email`` — this is enforced at the endpoint layer.

    Any subset of fields may be provided. Fields left unset are not touched.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    employment_type: list[str] | None = None
    for_website: str | None = None
    status: str | None = None
    is_fellow: bool | None = None
    department: str | None = None
    program: Any | None = None
    start_date: str | None = Field(
        default=None, description="ISO date (YYYY-MM-DD)."
    )
    work_email: str | None = None
    personal_email: str | None = None
    position: str | None = None
    dob: str | None = Field(
        default=None, description="ISO date of birth (YYYY-MM-DD)."
    )
    birthday_shoutout_opt_out: bool | None = None
    post_on_website: bool | None = None
    headshot: str | None = Field(
        default=None,
        description="URL of the headshot image.",
    )
    office_location: str | None = None
    home_address: str | None = None
    bio: str | None = None
    scope_of_work: str | None = None
    new_headshot_bio_to_website: str | None = None
    end_date: str | None = Field(
        default=None, description="ISO date (YYYY-MM-DD)."
    )
    tech_stack_selections: list[str] | None = None
    add_to_website_date: datetime | None = None


