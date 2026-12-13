"""
Centralised application settings loaded from environment variables.
Uses pydantic-settings so every value is validated at startup.
"""

from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── App ────────────────────────────────────────────────────────────
    APP_NAME: str = "RenPhil Hub API"
    DEBUG: bool = False
    # Loaded strictly from the ALLOWED_ORIGINS environment variable (JSON list)
    ALLOWED_ORIGINS: list[str]
    # Comma-separated emails granted "Hub Admin" without an Access Control
    # record. Only takes effect when DEBUG=true — local testing convenience,
    # never honored in production.
    # DEV_ADMIN_OVERRIDE_EMAILS: str = ""

    # Comma-separated emails that are ALWAYS Hub Admins, regardless of
    # `role_assignments` (plan_access_control_algorithm_2026-08-27.md §6.5,
    # §10 item 6 phase 3). A permanent recovery floor, not a transition
    # device: nothing ranks above `hub_admin`, so if every admin assignment
    # were revoked no one could restore one from inside the app. Set it in
    # the environment (Render / .env), never hardcoded here.
    BOOTSTRAP_ADMIN_EMAILS: str = ""

    @property
    def bootstrap_admin_emails(self) -> frozenset[str]:
        """Parsed, stripped, lower-cased ``BOOTSTRAP_ADMIN_EMAILS``."""
        return frozenset(
            e.strip().lower()
            for e in self.BOOTSTRAP_ADMIN_EMAILS.split(",")
            if e.strip()
        )

    # ── Google OAuth ───────────────────────────────────────────────────
    GOOGLE_CLIENT_ID: str
    GOOGLE_CLIENT_SECRET: str
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/auth/callback"
    # Comma-separated list of email domains allowed to log in.
    ALLOWED_EMAIL_DOMAIN: str = "renphil.org,centerforcivicfutures.org"

    @property
    def allowed_email_domains(self) -> list[str]:
        """Parsed, lower-cased set of allowed login domains."""
        return [
            d.strip().lower()
            for d in self.ALLOWED_EMAIL_DOMAIN.split(",")
            if d.strip()
        ]

    # ── JWT Tokens (issued after OAuth) ────────────────────────────────
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    # ── Google Drive ───────────────────────────────────────────────────
    GOOGLE_DRIVE_FOLDER_ID: str
    # Production: store the entire service-account JSON as a string in this var.
    # Local dev fallback: path to the JSON key file.
    GOOGLE_SERVICE_ACCOUNT_JSON: str | None = None
    GOOGLE_SERVICE_ACCOUNT_FILE: str = "service_account.json"

    # ── Google Calendar (shared events account) ────────────────────────
    # The calendar widget reads events from, and RSVPs viewers onto, a single
    # shared calendar owned by GOOGLE_CALENDAR_ID (e.g. cal@renphil.org). The
    # backend acts *as* that account using a refresh token it granted once via
    # scripts/get_calendar_refresh_token.py — deliberately NOT domain-wide
    # delegation, so a leaked token can touch only this one account's events.
    GOOGLE_CALENDAR_ID: str | None = None
    GOOGLE_CALENDAR_REFRESH_TOKEN: str | None = None
    # Passed as `sendUpdates` on attendee changes. "all" emails guests, "none"
    # adds/removes silently (the event still lands on the user's calendar).
    # Flip to "none" if "all" proves noisy on large events.
    GOOGLE_CALENDAR_SEND_UPDATES: str = "all"

    # ── Dify.ai ────────────────────────────────────────────────────────
    DIFY_API_BASE_URL: str = "https://api.dify.ai/v1"
    DIFY_API_KEY: str

    # ── Form builder (embedded forms) ──────────────────────────────────
    # The form-builder service the `/forms/*` endpoints proxy. Both are
    # optional so the app boots without them; the form endpoints answer a
    # clean 422 until they're set. The PAT itself is never configured here —
    # each caller supplies their own per request.
    FORM_BUILDER_BASE_URL: str | None = None
    # Sent as the `sourceUi` query param on every form-builder call.
    FORM_BUILDER_SOURCE_UI: str | None = None

    # ══════════════════════════════════════════════════════════════════
    # Airtable
    # ══════════════════════════════════════════════════════════════════
    # All Airtable base ids, table ids, personal access tokens and
    # field names are loaded strictly from the environment — no
    # in-code defaults are provided. Update the ``.env`` file to
    # change any of them.
    # ------------------------------------------------------------------

    # ── Personal access token ─────────────────────────────────────────
    AIRTABLE_API_KEY: str

    # ── Base ids ──────────────────────────────────────────────────────
    AIRTABLE_FUNDRAISING_BASE_ID: str
    AIRTABLE_FUND_PROGRAM_BASE_ID: str
    RENPHIL_HUB_BASE_ID: str

    # ── Table ids / names ─────────────────────────────────────────────
    # Fundraising base
    TOTAL_MOVED_AND_DEPLOYED_TABLE_NAME: str
    # Fund & Program Tracker base
    MASTER_LIST_FUNDS_AND_SUBPROGRAMS_TABLE: str
    GLOSSARY_TABLE: str
    ORG_FRIENDS_TABLE: str
    FUNDERS_TABLE: str
    FUNDS_AND_PROGRAMS_MONTHLY_CHECKIN_TABLE: str
    CHECKIN_REPORTING_PERIODS_TABLE: str
    DOC_TITLES_TABLE: str
    SHAREABLE_DOCS_TABLE: str
    CLUSTERS_TABLE: str
    AWARDED_OPPORTUNITIES_TABLE: str
    DELIVERABLES_TABLE: str
    # RenPhil Hub base
    ANNOUNCEMENTS_TABLE: str
    TICKETS_TABLE: str
    FEEDBACKS_TABLE: str
    GRANT_APPLICATION_RESOURCES_TABLE: str | None = None
    FINANCE_LINKS_TABLE: str
    GOOGLE_DOCS_TABS_TABLE: str
    OFFICE_SPACES_TABLE: str
    TEAMS_TABLE: str
    USERS_TABLE: str
    ROLES_TABLE: str
    PERMISSIONS_TABLE: str
    MEETING_CADENCE_TABLE: str
    USEFUL_LINKS_TABLE: str
    HR_AND_BENEFITS_TABLE: str
    ONBOARDING_TABLE: str
    ONBOARDING_CALLS_TABLE: str
    QUICK_LINKS_TABLE: str
    QUICK_ACTIONS_TABLE: str
    ONBOARDING_CHECKLIST_TABLE: str
    GENERAL_FUNDRAISING_RESOURCES_TABLE: str
    PARTNERSHIPS_LINKS_TABLE: str
    POLICY_LINKS_TABLE: str | None = None
    EVENTS_QUICK_LINKS_TABLE: str | None = None
    FINANCE_QUICK_LINKS_TABLE: str | None = None
    COMMS_QUICK_LINKS_TABLE: str
    HR_QUICK_LINKS_TABLE: str
    RENPHIL_DUE_DILIGENCE_LINKS_TABLE: str | None = None
    BOARD_MEMBER_LIST_TABLE: str | None = None
    ORGANIZATION_INFO_TABLE: str | None = None

    # ── Field names ───────────────────────────────────────────────────
    # Teams / Users
    TEAMS_WORK_EMAIL_FIELD: str
    USERS_WORK_EMAIL_FIELD: str
    USERS_ALIAS_EMAIL_FIELD: str
    USERS_NAME_FIELD: str
    USERS_FIRST_NAME_FIELD: str
    USERS_LAST_NAME_FIELD: str
    USERS_EMPLOYMENT_TYPE_FIELD: str
    USERS_STATUS_FIELD: str
    USERS_DEPARTMENT_FIELD: str
    USERS_PROGRAM_FIELD: str
    USERS_PROGRAM_NAMES_FIELD: str
    USERS_START_DATE_FIELD: str
    USERS_PERSONAL_EMAIL_FIELD: str
    USERS_POSITION_FIELD: str
    USERS_DOB_FIELD: str
    USERS_OFFICE_LOCATION_FIELD: str
    USERS_HOME_ADDRESS_FIELD: str
    USERS_BIO_FIELD: str
    USERS_SCOPE_OF_WORK_FIELD: str
    USERS_END_DATE_FIELD: str
    USERS_MANAGER_FIELD: str
    USERS_TECH_STACK_SELECTIONS_FIELD: str
    USERS_HEADSHOT_FIELD: str
    # Roles / Permissions
    ROLES_NAME_FIELD: str
    ROLES_PERMISSIONS_FIELD: str
    ROLES_SCOPE_FIELD: str
    PERMISSIONS_NAME_FIELD: str
    PERMISSIONS_DESCRIPTION_FIELD: str

    # ── Fundraising (Total Moved & Deployed) fields ───────────────────
    AT_F_AMOUNT: str
    AT_F_FISCAL_YEAR: str
    AT_F_OPP_REC_TYPE: str
    AT_F_ACCOUNT_NAME: str

    # ── Fund & Program Tracker fields ─────────────────────────────────
    AT_F_EXCLUDE_FROM_LISTS: str
    AT_F_EXCLUDE_FROM_REPORTING: str
    AT_F_STATUS: str
    AT_F_FUND_STATUS: str
    AT_F_SUB_TRACK_OF: str
    AT_F_SHARE_PUBLICLY: str
    AT_F_ONBOARDING_STATUS: str
    AT_F_ADD_TO_SHAREABLE_DOC: str
    AT_F_NAME: str
    AT_F_SCOPING_PROP_OVERVIEW: str
    AT_F_INITIATIVE_TYPE: str
    AT_F_FOCUS_AREAS: str
    AT_F_PROGRAM_LEAD_FELLOW: str
    AT_F_DAYS_UNTIL_DEADLINE: str
    AT_F_SUBMISSION_EXTENSION: str
    AT_F_REPORTING_LEAD: str
    AT_F_REPORT_COMPLETE: str
    AT_F_FLAG_FOR_DISCUSSION: str
    AT_F_PROGRAM_NAME: str
    AT_F_CHECKIN_HISTORY: str
    AT_F_CHECKIN_REPORTING_PERIOD: str
    AT_F_CLUSTER: str
    AT_F_CLUSTER_NAME: str = "Name"
    AT_F_DASHBOARD_DISPLAY: str
    AT_F_FOLLOWUP_INDICATED: str
    AT_F_DEADLINE: str
    AT_F_REVIEW_UNTIL: str
    AT_F_PERIOD: str

    # Primary-key field name shared by every Airtable table looked up by ID.
    AIRTABLE_ID_FIELD: str = "Id"

    # ── Announcements fields ──────────────────────────────────────────
    AT_F_ANN_TITLE: str
    AT_F_ANN_CONTENT: str
    AT_F_ANN_AUTHOR_EMAIL: str
    AT_F_ANN_CATEGORY: str
    AT_F_ANN_ATTACHMENTS: str
    AT_F_ANN_REVIEWER_COMMENTS: str
    AT_F_ANN_PRIORITY: str
    AT_F_ANN_APPROVED: str
    AT_F_ANN_STATUS: str
    AT_F_ANN_PUBLISH_TIME: str
    AT_F_ANN_EXPIRATION_TIME: str
    AT_F_ANN_APPROVED_BY: str

    # ── Feedbacks fields ───────────────────────────────────────────────
    AT_F_FEEDBACK_FROM: str
    AT_F_FEEDBACK_MESSAGE: str
    AT_F_FEEDBACK_SOURCE: str = "Source"
    AT_F_FEEDBACK_IMPRESSION: str = "Impression"
    AT_F_FEEDBACK_MESSAGE_ID: str = "Message ID"
    AT_F_FEEDBACK_QUERY: str = "Query"
    AT_F_FEEDBACK_RESPONSE: str = "Response"

    # ── Tickets fields ────────────────────────────────────────────────
    AT_F_TICKET_TITLE: str
    AT_F_TICKET_DESCRIPTION: str
    AT_F_TICKET_STATUS: str
    AT_F_TICKET_ASSIGNEE: str
    AT_F_TICKET_ASSIGNED_BY: str
    AT_F_TICKET_SOURCE: str
    AT_F_TICKET_CREATED_DATE: str
    AT_F_TICKET_DUE_DATE: str
    AT_F_TICKET_LAST_UPDATED: str
    AT_F_TICKET_LAST_UPDATED_BY: str
    AT_F_TICKET_COMMENTS: str
    AT_F_TICKET_PARENT_LINK: str

    # ── Grant Application Resources fields ────────────────────────────
    AT_F_GAR_DOCUMENT: str | None = None
    AT_F_GAR_DOCUMENT_URL: str | None = None
    AT_F_GAR_NOTES: str | None = None
    AT_F_GAR_ENTITY: str | None = None
    AT_F_GAR_TABS: str | None = None

    # ── Finance Links fields ──────────────────────────────────────────
    AT_F_FL_DOCUMENT: str
    AT_F_FL_DOCUMENT_URL: str

    # ── Office Spaces fields ──────────────────────────────────────────
    AT_F_OS_BRANCH: str
    AT_F_OS_ADDRESS: str
    AT_F_OS_DETAILS: str

    # ── Google Docs Tabs fields ───────────────────────────────────────
    AT_F_GDT_UI_PAGE: str

    # ── Quick Links fields ────────────────────────────────────────────
    AT_F_QL_ANCHOR_TEXT: str
    AT_F_QL_URL: str
    AT_F_QL_EMAIL: str
    AT_F_QL_ACTION: str
    AT_F_QL_QUICK_ACTIONS_LINK: str

    # ── Quick Actions fields ──────────────────────────────────────────
    AT_F_QA_ACTION: str

    # ── Partnerships Links fields ─────────────────────────────────────
    AT_F_PL_TEXT: str
    AT_F_PL_LINK: str
    AT_F_PL_CATEGORY: str
    AT_F_PL_TYPE: str

    # ── Policy Links fields ───────────────────────────────────────────
    AT_F_POL_TEXT: str | None = None
    AT_F_POL_URL: str | None = None

    # ── Events Quick Links fields ───────────────────────────────────
    AT_F_EQL_TITLE: str | None = None
    AT_F_EQL_ANCHOR_TEXT: str | None = None
    AT_F_EQL_TYPE: str | None = None
    AT_F_EQL_URL: str | None = None
    AT_F_EQL_EMAIL: str | None = None

    # ── Finance Quick Links fields ──────────────────────────────────
    AT_F_FQL_ANCHOR_TEXT: str | None = None
    AT_F_FQL_URL: str | None = None
    AT_F_FQL_ENTITY: str | None = None
    AT_F_FQL_TABS: str | None = None

    # ── Comms Quick Links fields ────────────────────────────────────
    AT_F_CQL_ANCHOR_TEXT: str = "Anchor Text"
    AT_F_CQL_TYPE: str = "Type"
    AT_F_CQL_URL: str = "URL"
    AT_F_CQL_EMAIL: str = "Email"

    # ── HR Quick Links fields ───────────────────────────────────────
    AT_F_HRQL_ANCHOR_TEXT: str = "Anchor Text"
    AT_F_HRQL_TYPE: str = "Type"
    AT_F_HRQL_URL: str = "URL"
    AT_F_HRQL_EMAIL: str = "Email"

    # ── RenPhil Due Diligence Links fields ────────────────────────
    AT_F_DDL_ANCHOR_TEXT: str | None = None
    AT_F_DDL_URL: str | None = None
    AT_F_DDL_ENTITY: str | None = None
    AT_F_DDL_TABS: str | None = None

    # ── Board Member List fields ─────────────────────────────────────
    AT_F_BM_TITLE: str | None = None
    AT_F_BM_FULL_NAME: str | None = None
    AT_F_BM_ROLE: str | None = None
    AT_F_BM_ORGANIZATION: str | None = None
    AT_F_BM_CONTACT: str | None = None
    AT_F_BM_ENTITY: str | None = None
    AT_F_BM_TABS: str | None = None
    # ── Organization Info fields ────────────────────────────────
    AT_F_OI_TITLE: str | None = None
    AT_F_OI_CONTENT: str | None = None
    AT_F_OI_ENTITY: str | None = None
    AT_F_OI_TABS: str | None = None    # ── Onboarding Checklist fields ──────────────────────────────────
    AT_F_OC_MASTER_LIST_FUNDS_SUBPROGRAMS: str
    # ══════════════════════════════════════════════════════════════════
    # Slack webhook
    # ══════════════════════════════════════════════════════════════════
    # Signing secret used to verify Slack request signatures
    # (X-Slack-Signature + X-Slack-Request-Timestamp).
    SLACK_SIGNING_SECRET: str | None = None
    # Slack channel id where the /tickets slash command is allowed.
    SLACK_TICKETS_ALLOWED_CHANNEL_ID: str | None = None
    # Organization email domain (e.g. ``renphil.org``) used to construct
    # the ``assigned_by`` email from the Slack ``user_name`` field.
    ORG_DOMAIN: str | None = None

    # ══════════════════════════════════════════════════════════════════
    # Airtable → Hub sync (AI Docs/plan_airtable_sync_v2_2026-10-21.md)
    # ══════════════════════════════════════════════════════════════════
    # All in the RenPhil Hub base (RENPHIL_HUB_BASE_ID). Prefixed
    # AIRTABLE_SYNC_ because CLUSTERS_TABLE above already names the Fund &
    # Program base's clusters table. Optional so the app boots without them;
    # the sync endpoints that need one report it missing.
    AIRTABLE_SYNC_PROGRAM_ROLES_TABLE: str | None = None
    AIRTABLE_SYNC_PROGRAM_ROLES_DESIGNATION_FIELD: str | None = None
    AIRTABLE_SYNC_PROGRAM_ROLES_EMPLOYEE_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_PROGRAM_ROLES_PROGRAM_RECORD_ID_FIELD: str | None = None
    # Cluster table
    AIRTABLE_SYNC_CLUSTERS_TABLE: str | None = None
    AIRTABLE_SYNC_CLUSTERS_NAME_FIELD: str | None = None
    AIRTABLE_SYNC_CLUSTERS_RECORD_ID_FIELD: str | None = None
    # "Public incl. Finance Dashboard" (the programs)
    AIRTABLE_SYNC_PROGRAMS_TABLE: str | None = None
    AIRTABLE_SYNC_PROGRAMS_NAME_FIELD: str | None = None
    AIRTABLE_SYNC_PROGRAMS_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_PROGRAMS_CLUSTER_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_PROGRAMS_CLUSTER_LINK_FIELD: str | None = None
    # Users (USERS_TABLE): the fields the USERS_* settings above don't cover.
    AIRTABLE_SYNC_USERS_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_IS_FELLOW_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_BIRTHDAY_OPT_OUT_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_POST_ON_WEBSITE_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_NEW_HEADSHOT_BIO_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_ADD_TO_WEBSITE_DATE_FIELD: str | None = None
    # The sync's own names for four fields whose shared USERS_* setting
    # names a field Airtable doesn't have (owner, 2026-10-23). Blank → the
    # shared setting is used.
    AIRTABLE_SYNC_USERS_START_DATE_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_END_DATE_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_OFFICE_LOCATION_FIELD: str | None = None
    AIRTABLE_SYNC_USERS_TECH_STACK_FIELD: str | None = None
    # Where the sync reads from (AI Docs/plan_airtable_middleware_2026-12-10.md
    # §3.1): `airtable` (the direct read above, until the cutover) or
    # `middleware` (the colleague's middleware; then the sync needs none of
    # the base / table / field settings above, and the field names are the
    # code constant airtable_reader.MIDDLEWARE_FIELDS). Blank = `airtable`.
    # Read once per run; switch only while no run is running.
    AIRTABLE_SYNC_SOURCE: str | None = None
    # The middleware's base URL: https:// only (http:// only for localhost,
    # a local fake). Checked by airtable_reader.build_config, not here, so a
    # bad value never stops the app booting.
    AIRTABLE_MIDDLEWARE_URL: str | None = None
    # Sent as X-API-Key. A secret: never logged or shown.
    AIRTABLE_MIDDLEWARE_API_KEY: str | None = None
    # The environment's write switch for the middleware (plan §5.4, R23):
    # `on` = 2-way writes really go through the middleware; anything else
    # (blank, off, true, 1, yes...) = off. Dev, Sandbox and prod reach the
    # same Airtable tables, so while the sync reads through the middleware a
    # table is written only when BOTH this and its AIRTABLE_SYNC_WRITE_*
    # switch are on (airtable_writer.simulated_reason). Not used in direct mode.
    AIRTABLE_MIDDLEWARE_WRITES: str | None = None

    # ── 2-way sync: writing to Airtable (plan_airtable_two_way_sync §5.2, §5.8) ──
    # Read by services/airtable_sync/airtable_writer.py only. Dev, Sandbox and
    # prod read the SAME Airtable bases, so each switch is off unless set to
    # true: with a switch off, the writer locates, reads and validates but
    # never writes, and reports the operation as simulated.
    AIRTABLE_SYNC_WRITE_SCOPES: bool = False  # clusters, programs, the cluster bridge cell
    AIRTABLE_SYNC_WRITE_USERS: bool = False  # Users HR fields and new Users rows
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES: bool = False  # Program Roles cells, new and deleted rows
    # 2W-9A (§5.17): the additions one run may send per table (simulated ones
    # count too); the rest wait for the next run. 0 = a run sends none.
    AIRTABLE_SYNC_AUTO_ADD_MAX: int = 25
    # The token for writes. Blank → AIRTABLE_API_KEY. A secret: never log it.
    AIRTABLE_SYNC_WRITE_API_KEY: str | None = None
    # Scope names are written to the synced COPIES the sync reads, in the
    # RenPhil Hub base (2-way plan D3; never the Fund & Program Tracker base).
    # Base blank → RENPHIL_HUB_BASE_ID; table blank → the read setting
    # (AIRTABLE_SYNC_CLUSTERS_TABLE / AIRTABLE_SYNC_PROGRAMS_TABLE); field
    # names blank → the sync's read settings (AIRTABLE_SYNC_CLUSTERS_* /
    # AIRTABLE_SYNC_PROGRAMS_*). Set these only to point at a test base.
    AIRTABLE_SYNC_WRITE_CLUSTERS_BASE: str | None = None
    AIRTABLE_SYNC_WRITE_CLUSTERS_TABLE: str | None = None
    AIRTABLE_SYNC_WRITE_CLUSTERS_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_CLUSTERS_NAME_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAMS_BASE: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAMS_TABLE: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAMS_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAMS_NAME_FIELD: str | None = None
    # Cluster links (2-way plan §5.6.4, §5.8 "The bridge", D18; 2W-6). The Hub
    # writes the program's full list of ORIGINAL cluster ids into one text
    # field of the programs copy (the bridge); the colleague's automation in
    # the original sets the link and clears the bridge. No link field is
    # written ("Program Cluster" neither), and only the program side (F18).
    # The automation REPLACES the link with the list (D27). The read field is
    # "Cluster Record Id" (blank → AIRTABLE_SYNC_PROGRAMS_CLUSTER_RECORD_ID_FIELD),
    # read live at the click. The separator: "," until F16. An empty list (a
    # program's last cluster removed) is written as the clear word, since an
    # empty bridge does nothing: "empty", "none" or "null" (F17).
    AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_BRIDGE_FIELD: str = "Bridge Field to Cluster Record Id"
    AIRTABLE_SYNC_WRITE_PROGRAMS_CLUSTER_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_BRIDGE_SEPARATOR: str = ","
    AIRTABLE_SYNC_WRITE_BRIDGE_CLEAR_VALUE: str = "none"
    # Origin on a row the Hub creates (2-way plan §5.6.3, §5.8; R12, D26).
    # The programs copy's Origin field (F9): blank → Hub-made programs are
    # not sent, only counted (`hub_programs_origin_unset`). The value written
    # there must already be one of the field's choices (no typecast). The
    # Cluster copy's Origin field (F12): blank → a cluster is created with
    # its name only. A Cluster Origin, once set, takes the same value.
    AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAMS_ORIGIN_HUB_VALUE: str = "Hub"
    AIRTABLE_SYNC_WRITE_CLUSTERS_ORIGIN_FIELD: str | None = None
    # Users and Program Roles: where Airtable accepts writes is not settled
    # (plan §4, B-1). Blank → the base and table the sync reads
    # (RENPHIL_HUB_BASE_ID, USERS_TABLE / AIRTABLE_SYNC_PROGRAM_ROLES_TABLE);
    # field names blank → the sync's read settings.
    AIRTABLE_SYNC_WRITE_USERS_BASE: str | None = None
    AIRTABLE_SYNC_WRITE_USERS_TABLE: str | None = None
    # Users field names that differ in the write target, as
    # "logical=Airtable name;logical=Airtable name" (logical names as in
    # airtable_reader.USERS, e.g. "status=Employee Status;record_id=Record ID").
    AIRTABLE_SYNC_WRITE_USERS_FIELD_NAMES: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_BASE: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_TABLE: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_RECORD_ID_FIELD: str | None = None
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_DESIGNATION_FIELD: str | None = None
    # Program Roles rows (2-way plan §5.7.5, §5.8 "The bridge", D18; 2W-8). A
    # new row gets the ORIGINAL person and program ids in these two text
    # fields (plus Designation) and never the pair key, which the colleague's
    # automation fills through the link. A moved assignment updates the
    # program bridge of the existing row (default on); off: a new row, then
    # the old one is deleted (§5.7.1).
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_EMPLOYEE_BRIDGE_FIELD: str = "Bridge Field to Original Employee Record ID"
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_PROGRAM_BRIDGE_FIELD: str = "Bridge Field to Original Program Record ID"
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES_MOVE_BY_UPDATE: bool = True

    # ══════════════════════════════════════════════════════════════════
    # Cloudflare R2: headshots copied by the Airtable sync (plan v2 §7)
    # ══════════════════════════════════════════════════════════════════
    # Optional: without them the sync skips the Headshot field (one warning
    # per run). The two keys are secrets: never log or print them.
    R2_ACCESS_KEY_ID: str | None = None
    R2_SECRET_ACCESS_KEY: str | None = None
    R2_BUCKET: str | None = None
    R2_ENDPOINT_URL: str | None = None
    R2_KEY_PREFIX: str | None = None  # e.g. "headshots/" (trailing slash)
    R2_PUBLIC_BASE_URL: str | None = None  # e.g. "https://pub-….r2.dev"

    # ══════════════════════════════════════════════════════════════════
    # Gemini (Google Generative AI)
    # ══════════════════════════════════════════════════════════════════
    GEMINI_API_KEY: str | None = None
    GEMINI_MODEL: str = "gemini-2.5-flash"

    # ══════════════════════════════════════════════════════════════════
    # Cache (Upstash Redis over REST)
    # ══════════════════════════════════════════════════════════════════
    # When either URL or TOKEN is missing, the endpoint cache is disabled
    # and every GET goes straight to Airtable (no error is raised).
    UPSTASH_REDIS_REST_URL: str | None = None
    UPSTASH_REDIS_REST_TOKEN: str | None = None
    # Bumping this rotates the cache namespace and effectively wipes it.
    CACHE_VERSION: str = "v1"

    # ── Airtable widget row cache (plan_airtable_widget_caching_2026-08-06.md) ──
    # TTL is deliberately several multiples of the refresh interval — it is a
    # garbage collector for abandoned keys, not the freshness mechanism (a
    # scheduled refresh call is). See the plan's §4.3 / landmine L1.
    AIRTABLE_CACHE_TTL_SECONDS: int = 1800
    # Guards below AIRTABLE_CACHE_MAX_ROWS/_BYTES are checked while walking a
    # widget's full result set; a breach means the table is served live
    # through the original per-page path instead of being cached — never
    # silently truncated. See the plan's §5.4.
    #
    # MAX_ROWS is a sanity ceiling ONLY — it has no relationship to any
    # Upstash limit, and at 10,000 it was the thing actually deciding what
    # got cached: a 15,000-row table was rejected purely by this counter
    # while sitting inside every real limit (measured — the 5 MB byte guard
    # would not trigger until ~19,000 rows of a realistic 8-column shape).
    # Raised to 50,000 per plan_airtable_cache_scaling_2026-08-08.md §4.2.
    # Safe only because §4.1 made the walk's byte accounting incremental —
    # the old per-page re-encode of the whole accumulated list was quadratic
    # and would have made every warm dramatically slower here (landmine L10).
    AIRTABLE_CACHE_MAX_ROWS: int = 50_000
    # A real, well-chosen guard: Upstash hard-rejects requests over 10 MiB
    # ("ERR max request size exceeded. Limit: 10485760 bytes"), so this is a
    # deliberate ~48% margin. Deliberately NOT raised. Note it is measured
    # against the UNCOMPRESSED payload, which is the conservative direction —
    # §4.3's gzip lands ~4.8x below it on the wire.
    AIRTABLE_CACHE_MAX_BYTES: int = 5_000_000
    # Shared secret for POST /data/airtable/cache/refresh — same shape as
    # AGENT_SYNC_TOKEN below, sent as X-Sync-Token. Unset ⇒ 503.
    CACHE_REFRESH_TOKEN: str | None = None
    # Shared secret for POST /v2/airtable-sync/tick (the Airtable → Hub
    # sync's scheduler, called by the same cron), sent as X-Sync-Token.
    # Unset ⇒ 503: no scheduled runs.
    AIRTABLE_SYNC_TOKEN: str | None = None
    # A scheduled refresh will NOT re-walk a widget whose cached entry is
    # younger than this (plan_airtable_cache_scaling_2026-08-08.md §4.4).
    #
    # Deliberately just UNDER the intended 5-minute cron cadence: a normal
    # tick still refreshes every widget, so data freshness is unchanged, but
    # a duplicate/overlapping run — or a widget a reader's own read-through
    # warmed moments ago — costs one GET instead of a full Airtable walk.
    # Raising this above the cron interval trades freshness for less Airtable
    # traffic; that is a deliberate policy change, not the default.
    AIRTABLE_CACHE_MIN_REFRESH_SECONDS: int = 240
    # Single-flight lock TTL, shared by BOTH the scheduled refresh and the
    # read path's own warm-on-miss — both do the exact same full-table walk,
    # so both need a TTL that can outlive it. (Originally the read path used
    # a separate, shorter, hardcoded 120s; that let a walk near
    # AIRTABLE_CACHE_MAX_ROWS outlive its own lock — at 500 pages the
    # throttle alone is ~125s, and real request time pushes it further. A
    # lock whose holder is still working when the TTL expires lets a second
    # caller acquire the same key and start a second concurrent walk of the
    # same base, which is exactly what the lock exists to prevent.) Sized
    # under the cron interval so a crashed run self-heals by the next tick
    # rather than wedging the widget.
    AIRTABLE_CACHE_REFRESH_LOCK_SECONDS: int = 300
    # TTL for the negative-cache marker written when a warm attempt
    # confirms a widget is oversized or when the walk itself fails (e.g. an
    # Airtable 429 or transport error). Without this, EVERY request against
    # a known-bad widget repeats the full walk just to rediscover the same
    # outcome — up to AIRTABLE_CACHE_MAX_ROWS/MAX_BYTES worth of throttled
    # Airtable calls, thrown away, on every single request. Deliberately
    # short: long enough to damp a request burst, short enough that a
    # transient failure (a single 429) or a since-shrunk table recovers
    # quickly on its own without waiting for a scheduled refresh.
    AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS: int = 60
    # TTL for the SAME negative-cache marker, but as written by the
    # scheduled refresh (`warm_widget_cache`) rather than a live reader.
    # Deliberately much longer than AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS above
    # (plan_airtable_cache_scaling_2026-08-08.md, finding #3's cron-side
    # gap): a live reader wants "recovers within a request or two", but the
    # cron ticks every ~5 minutes regardless (AIRTABLE_CACHE_MIN_REFRESH_
    # SECONDS's own cadence) — reusing the 60s TTL there would mean a
    # persistently oversized/failing widget gets re-walked to the cap on
    # EVERY tick, forever, since 60s always lapses before the next one.
    # 900s (3 ticks) keeps that from happening while still self-healing
    # within ~15 minutes if the table shrinks back down or the failure was
    # transient — far short of needing a new ticket. A live reader arriving
    # while THIS longer marker is active still benefits from it (same key,
    # same check in `_get_or_warm_widget_cache`) — a free side effect of
    # sharing one marker between both paths.
    AIRTABLE_CACHE_REFRESH_NEGATIVE_TTL_SECONDS: int = 900

    # ── Airtable widget lock-contention retry (no-live-fallback callers) ──
    # Metric/Chart widgets have no live fallback: a base-lock loss to a
    # sibling widget on the same base used to return `available=false` on the
    # spot, so the same component could flip false→value between two adjacent
    # calls purely on contention. These `patient` callers instead retry both
    # the per-fingerprint AND the per-base lock on this shared schedule
    # (Table/Full and the cron keep the original single-attempt behavior).
    #
    # Retry count and base interval are shared by BOTH locks; only the jitter
    # ranges differ. Total worst-case wait is bounded by
    # MAX_ATTEMPTS × (BASE_INTERVAL + jitter_max), by design — there is no
    # separate total-wait cap because the interval is fixed, not exponential.
    AIRTABLE_CACHE_LOCK_RETRY_MAX_ATTEMPTS: int = 4
    AIRTABLE_CACHE_LOCK_RETRY_BASE_INTERVAL_SECONDS: float = 2.0
    # Per-base jitter, added to the base interval each attempt.
    AIRTABLE_CACHE_BASE_LOCK_JITTER_MIN_SECONDS: float = 0.5
    AIRTABLE_CACHE_BASE_LOCK_JITTER_MAX_SECONDS: float = 2.0
    # Fingerprint-lock jitter starts `..._FINGERPRINT_LOCK_JITTER_GAP_SECONDS`
    # ABOVE the per-base jitter MAX and spans this width, so a fingerprint-lock
    # waiter's per-attempt interval is STRICTLY longer than any base-lock
    # waiter's — the lead request (holding the fingerprint lock while waiting
    # on the base lock) is never out-waited by the followers polling behind
    # it, which would otherwise return `available=false` while the lead is
    # still mid-contention.
    AIRTABLE_CACHE_FINGERPRINT_LOCK_JITTER_RANGE_SECONDS: float = 2.0
    AIRTABLE_CACHE_FINGERPRINT_LOCK_JITTER_GAP_SECONDS: float = 1.0

    # ── Airtable widget viewer controls (plan_airtable_widget_viewer_controls_2026-08-12.md) ──
    # Schema churns far less than rows, so it gets its own, much longer TTL
    # rather than riding the row cache's 30-minute one.
    AIRTABLE_SCHEMA_CACHE_TTL_SECONDS: int = 21_600   # 6h

    # Hard cap on rows shipped in ONE /rows/full response, checked AFTER
    # personalization and projection (§2.4). Past it the endpoint reports
    # available=False and the widget falls back to the paginated view.
    #
    # Sized against transfer, not DOM: the client-side pager (§4.6) bounds
    # rendered nodes to one page regardless of table size, so this number only
    # governs payload and the cost of one in-memory filter pass. At the
    # benchmarked 8-column shape (~260 B/row raw, plan_airtable_cache_scaling
    # §"measured facts") 10,000 rows is ~2.6 MB uncompressed — there is no gzip
    # middleware on this app (main.py:63). Deliberately BELOW
    # AIRTABLE_CACHE_MAX_ROWS (50,000): a table between the two is cached and
    # pageable but has no toolbar.
    AIRTABLE_WIDGET_FULL_VIEW_MAX_ROWS: int = 10_000

    # Client-side page size once the whole table is in the browser (§4.6).
    # Matches today's server page size so visual density is unchanged.
    AIRTABLE_WIDGET_FULL_VIEW_PAGE_SIZE: int = 100

    # ── Airtable Chart widget (plan_airtable_chart_widget_2026-08-13.md) ──
    # Default number of groups a chart widget shows before the remainder is
    # folded into a single 'Other' bucket, when the widget stores no preference.
    AIRTABLE_CHART_DEFAULT_MAX_GROUPS: int = 10

    # Hard ceiling on that number regardless of what a widget asks for. Bounds
    # the response and the rendered DOM: a group-by on a high-cardinality field
    # (a name, an email, a record id) would otherwise produce thousands of
    # slices, none of them readable. The client's maxGroups is a preference
    # clamped by this, never a ceiling of its own.
    AIRTABLE_CHART_MAX_GROUPS: int = 50

    # ══════════════════════════════════════════════════════════════════
    # RenPhil Agent API (server-to-server only)
    # ══════════════════════════════════════════════════════════════════
    # The Hub backend proxies knowledge-update requests so SYNC_TOKEN is
    # never shipped to browser JavaScript.
    AGENT_API_URL: str | None = None
    AGENT_SYNC_TOKEN: str | None = None
    AGENT_MODELS_TIMEOUT_SECONDS: float = Field(default=45.0, ge=1.0, le=120.0)

    # ══════════════════════════════════════════════════════════════════
    # Tab / SBN-node locking (plan_access_control_algorithm_2026-08-27.md §6.6)
    # ══════════════════════════════════════════════════════════════════
    # A lock past this age with no refresh is STALE and claimable by any
    # authenticated user (§0 of the locking session: no edit(n) gate exists
    # yet — resource_grants is empty in production, so gating locks on it
    # today would mean only Hub Admins could lock anything). Re-entry by the
    # same holder refreshes it. Owner-picked value, 2026-09-03: 4 hours.
    # Shared by both lock systems — TabV2.locked_at (a real column) and an
    # SBN node's component.props["locked_at"] (a JSONB key, no column) —
    # so the two stay on one TTL rather than silently drifting apart.
    TAB_LOCK_TTL_SECONDS: int = 14_400  # 4h

    # ══════════════════════════════════════════════════════════════════
    # Bookmarks (Postgres `bookmarks` table)
    # ══════════════════════════════════════════════════════════════════
    # Table and column names are env-driven so a rename on the database side
    # never requires a code change — matching this codebase's convention of
    # keeping physical names out of the source.
    BOOKMARKS_TABLE: str = "bookmarks"
    BOOKMARKS_ID_FIELD: str = "id"
    BOOKMARKS_USER_ID_FIELD: str = "user_id"
    BOOKMARKS_LINK_FIELD: str = "bookmark_link"
    BOOKMARKS_SAVED_AT_FIELD: str = "saved_at"
    BOOKMARKS_TYPE_FIELD: str = "type"
    BOOKMARKS_TITLE_FIELD: str = "bookmark_title"

    # ══════════════════════════════════════════════════════════════════
    # Hub product-usage analytics (`hub_product_events`)
    # ══════════════════════════════════════════════════════════════════
    # Which deployment this API is: `local`, `sandbox` or `production`. Stamped
    # server-side on every product-usage event so Sandbox clicks can never be
    # counted as Production ones; the browser never supplies it. Unset (or any
    # other value) is recorded as `unconfigured` rather than guessed.
    HUB_ENVIRONMENT: str = ""
    # Days of product analytics events and active time to keep. `0`/`off`
    # disables purging; anything outside 30–3650 makes the purge refuse to run.
    # Kept as text so a bad value can never stop the API from starting; it is
    # parsed by `product_analytics_service.parse_retention_days`.
    PRODUCT_ANALYTICS_RETENTION_DAYS: str = "365"
    # Archive-before-delete for age-expired product analytics: a private
    # Cloudflare R2 bucket reached through its S3-compatible endpoint
    # (`https://<ANALYTICS_ARCHIVE_R2_ACCOUNT_ID>.r2.cloudflarestorage.com`). All four values are
    # required by `scripts/archive_product_analytics.py` and validated there
    # (`product_analytics_archive.R2Config.from_settings`); the API never reads
    # them and never starts worse without them. Use an API token scoped to
    # this one bucket with Object Read & Write only. Never log these values.
    ANALYTICS_ARCHIVE_R2_ACCOUNT_ID: str = ""
    ANALYTICS_ARCHIVE_R2_ACCESS_KEY_ID: str = ""
    ANALYTICS_ARCHIVE_R2_SECRET_ACCESS_KEY: str = ""
    ANALYTICS_ARCHIVE_R2_BUCKET_NAME: str = ""
    # A SECOND token for `scripts/reconcile_product_analytics_archives.py`
    # only. The reconciliation lists, reads and deletes STAGING objects and
    # never writes; Cloudflare's token levels cannot exclude delete or list,
    # so that restriction is in the code, not in the token — keep the two
    # identities separate anyway. Leave empty on the API and on the writer's
    # schedule.
    ANALYTICS_ARCHIVE_R2_RECONCILE_ACCESS_KEY_ID: str = ""
    ANALYTICS_ARCHIVE_R2_RECONCILE_SECRET_ACCESS_KEY: str = ""
    # Key prefix inside the bucket; archives live under
    # `<prefix>/<environment>/<events|engagements>/v<format>/...`.
    PRODUCT_ANALYTICS_ARCHIVE_PREFIX: str = "hub-product-analytics"
    # Per R2 operation, in seconds; validated by the archive commands.
    PRODUCT_ANALYTICS_ARCHIVE_STORAGE_TIMEOUT_SECONDS: str = "240"
    # Dedicated scheduler credential; never expose it to the browser.
    PRODUCT_ANALYTICS_ARCHIVE_TRIGGER_TOKEN: str = ""
    # Whether archives carry the internal View As diagnostics
    # (`view_as_role_key`, `view_as_scope_key`, `view_as_context`). Default
    # `omit` (decided 2026-11-03): the real actor identity analytics needs is
    # kept, the diagnostics are not, and once the live rows are deleted they
    # cannot be restored. `include` must be set explicitly — see
    # PRODUCT_ANALYTICS_ARCHIVE.md, "Privacy".
    PRODUCT_ANALYTICS_ARCHIVE_VIEW_AS: str = "omit"

    @property
    def hub_environment(self) -> str:
        value = self.HUB_ENVIRONMENT.strip().lower()
        return value if value in {"local", "sandbox", "production"} else "unconfigured"


def get_settings() -> Settings:
    """Return a cached singleton of the application settings."""
    return Settings()  # type: ignore[call-arg]
