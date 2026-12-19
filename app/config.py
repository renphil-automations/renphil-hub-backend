"""
Centralised application settings loaded from environment variables.
Uses pydantic-settings so every value is validated at startup.
"""

import base64
import re
import ipaddress
import os
import threading
from functools import lru_cache
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ORDINALS = (
    "first", "second", "third", "fourth", "fifth",
    "sixth", "seventh", "eighth", "ninth", "tenth",
)


def parse_encryption_key_list(raw: str | None) -> list[str]:
    """Split a comma-separated key list: strip each entry, drop empty ones.

    `None`, `""` and whitespace-only all mean "no key"
    (plan_airtable_pat_encryption_2026-12-08.md §4.1, owner 2026-12-08).
    """
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


# An AES-256 key as configured: 32 bytes in url-safe base64, padded (44
# characters, the last one "="). Strict on purpose: the standard alphabet's
# "+" and "/", missing padding or stray characters are refused, not repaired.
_ENCRYPTION_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}=$")


def decode_encryption_key(key: str) -> bytes:
    """The 32 raw bytes of an AES-256 key (stripped first), or `ValueError`.
    The message never contains the key."""
    key = key.strip()
    if not _ENCRYPTION_KEY_RE.match(key):
        raise ValueError("not a 32-byte url-safe base64 key")
    raw = base64.urlsafe_b64decode(key)
    if len(raw) != 32:  # pragma: no cover - 43 chars + "=" is always 32 bytes
        raise ValueError("not a 32-byte url-safe base64 key")
    return raw


def _is_encryption_key(key: str) -> bool:
    try:
        decode_encryption_key(key)
    except ValueError:
        return False
    return True

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_cidrs(value: str) -> tuple[IPNetwork, ...]:
    """Parse a comma-separated CIDR list; ``ValueError`` names a bad entry."""
    networks = []
    for raw in (value or "").split(","):
        entry = raw.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError as exc:
            raise ValueError(f"TRUSTED_PROXY_CIDRS: invalid CIDR {entry!r}") from exc
    return tuple(networks)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # A validation error must never repeat the input: for this class the
        # input is every setting, secrets and the PAT encryption keys
        # included, and the boot error goes to the deploy log.
        hide_input_in_errors=True,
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

    # ── MCP OAuth authorization server ────────────────────────────────
    # Hub is the issuer. The private RS256 key is held only by Hub; MCP
    # receives the matching public JWKS document.
    #
    # Invalid MCP OAuth configuration (a missing or non-HTTPS issuer outside
    # loopback, an unparsable client registry, a client listed in
    # MCP_OAUTH_CLIENT_PROVIDERS_JSON that is missing from
    # MCP_OAUTH_CLIENTS_JSON or has no valid redirect URIs, an unsafe
    # TRUSTED_PROXY_CIDRS, or any invalid hardening setting below) never stops
    # Hub from starting: start-up logs one ERROR naming the settings and MCP
    # OAuth fails closed for every provider, not only the misconfigured one
    # (every MCP OAuth endpoint answers 503, external MCP clients are
    # refused). Add a provider's MCP_OAUTH_CLIENTS_JSON entry and its
    # MCP_OAUTH_CLIENT_PROVIDERS_JSON mapping in the same deploy. See
    # mcp_oauth_hardening.configuration_errors.
    MCP_OAUTH_ENABLED: bool = False
    MCP_OAUTH_ISSUER: str | None = None
    MCP_OAUTH_AUDIENCE: str = "renphil-data-mcp"
    # Exact clients and exact callbacks only; wildcard redirects are rejected.
    MCP_OAUTH_CLIENTS_JSON: str = "{}"
    # {"<client_id>": "claude" | "chatgpt" | "gemini"}: each key is the exact
    # client_id used as a key in MCP_OAUTH_CLIENTS_JSON; one client per
    # provider; the Hub Agent client may not be mapped.
    MCP_OAUTH_CLIENT_PROVIDERS_JSON: str = "{}"
    # Authorization code lifetime, 30..600 s (out of range refuses to start).
    MCP_OAUTH_CODE_TTL_SECONDS: int = Field(default=120, ge=30, le=600)
    # Default access-token lifetime, 60..3600 s (out of range refuses to
    # start; it used to be clamped silently). It must agree with the MCP
    # server: RENPHIL_MCP_OAUTH_MAX_TOKEN_LIFETIME_SECONDS (default 3600)
    # bounds every token, and RENPHIL_MCP_BEARER_MAX_TOKEN_LIFETIME_SECONDS
    # (default 600) every unbound token, so any MCP_OAUTH_BEARER_PROVIDERS
    # provider's effective lifetime (this value, or its entry in
    # MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON) above 600 s makes MCP OAuth fail
    # closed. Also used for the Hub Agent's delegated tokens.
    MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS: int = Field(default=300, ge=60, le=3600)
    MCP_OAUTH_AGENT_CLIENT_ID: str = "renphil-agent"
    MCP_OAUTH_SIGNING_PRIVATE_KEY: str | None = None
    MCP_OAUTH_SIGNING_KEY_ID: str | None = None
    # Key rotation overlap: JSON object {"<kid>": "<RSA public key PEM>"} of
    # keys published in the JWKS but never used to sign - the next key before
    # signing switches to it, or the previous key until its tokens expire.
    # Public keys only (a private PEM is rejected); each kid must differ from
    # MCP_OAUTH_SIGNING_KEY_ID. Empty (default): only the signing key.
    MCP_OAUTH_SIGNING_PUBLIC_KEYS_NEXT: str = ""
    # Comma-separated subset of claude,chatgpt,gemini whose hosted connectors
    # cannot sign DPoP proofs. For these providers only, /token issues an
    # unbound Bearer token when no DPoP header is sent; a DPoP header is
    # still validated and binds the token. Empty (default): DPoP is required
    # for every external provider. Unknown names fail start-up.
    MCP_OAUTH_BEARER_PROVIDERS: str = ""
    # RFC 8707: the MCP server's resource URL (e.g. https://mcp.example/mcp).
    # A ``resource`` parameter sent to /authorize or /token must equal it
    # (a trailing slash is ignored), otherwise ``invalid_target``. Requests
    # without ``resource`` are unaffected. Unset: any ``resource`` is refused.
    MCP_OAUTH_RESOURCE_URL: str | None = None
    # Rotating refresh tokens for external MCP clients (off by default). When
    # on, the code exchange also returns an opaque refresh token (stored only
    # as a SHA-256 digest in mcp_oauth_refresh_tokens, which must exist
    # first); reuse of a rotated token revokes its whole family.
    # External clients only: /authorize binds the request to the browser with
    # a 10-minute HttpOnly cookie, and after Hub sign-in a server-rendered
    # consent page (provider + scope, CSRF-protected Approve/Deny) must be
    # approved before a code is issued. The Agent token path is unaffected.
    MCP_OAUTH_CONSENT_REQUIRED: bool = True
    # Per verified Hub user limit on /mcp/oauth/agent-token (delegated MCP
    # tokens for the Hub Agent), in the shared MCP OAuth limiter store.
    MCP_OAUTH_AGENT_TOKEN_RATE_LIMIT_PER_MINUTE: int = Field(default=120, ge=1, le=100_000)
    MCP_OAUTH_REFRESH_TOKENS_ENABLED: bool = False
    # Idle lifetime of one refresh token (5 minutes to 30 days, default 7 days)
    # and absolute lifetime of a login's family (1 to 90 days, default 30).
    MCP_OAUTH_REFRESH_TOKEN_IDLE_SECONDS: int = Field(default=7 * 24 * 3600, ge=300, le=30 * 24 * 3600)
    MCP_OAUTH_REFRESH_FAMILY_MAX_SECONDS: int = Field(default=30 * 24 * 3600, ge=3600, le=90 * 24 * 3600)

    # ── External MCP client hardening (all off by default) ────────────
    # JSON {"<provider>": ["<CIDR>", ...]} (providers: claude, chatgpt,
    # gemini). A listed provider may use /token (authorization_code and
    # refresh_token) only from inside its CIDRs; otherwise invalid_client.
    # The caller address honours X-Forwarded-For ONLY when the direct peer is
    # in TRUSTED_PROXY_CIDRS (and sends a single X-Forwarded-For line), so
    # behind a proxy that must be set or every request is denied. Strict
    # CIDRs, nothing broader than /16 IPv4 or /32 IPv6 (same rule as the MCP
    # server); an invalid value makes MCP OAuth fail closed (see above).
    # "{}" (default): off.
    MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON: str = "{}"
    # Per-minute, per-network refresh limit for networks inside a provider's
    # MCP_OAUTH_PROVIDER_SOURCE_CIDRS_JSON ranges (shared provider egress).
    # Default: the ordinary per-network refresh limit (30).
    MCP_OAUTH_PROVIDER_NETWORK_REFRESH_LIMIT_PER_MINUTE: int = Field(default=30, ge=1, le=100_000)
    # Access tokens issued with a refresh token carry ``sid`` (the refresh
    # family). The Agent's per-tool-call live ACL check then requires a live
    # family for that sid (X-RenPhil-MCP-Sid) for external clients: revoked,
    # expired, unknown or missing -> 403, so /revoke, admin revocation and
    # anomaly revocation stop already-issued access tokens. This is ALWAYS ON
    # while MCP_OAUTH_REFRESH_TOKENS_ENABLED=true and an external client is
    # mapped; an explicit false is ignored with a start-up WARNING. The Hub
    # Agent's own tokens are never checked. true without refresh tokens is a
    # configuration error (MCP OAuth fails closed). Unset (default): automatic.
    MCP_OAUTH_SESSION_LIVE_CHECK_ENABLED: bool | None = None
    # Comma-separated providers allowed only one live refresh family per
    # (user, client): a new code exchange revokes the older ones. Default "".
    MCP_OAUTH_SINGLE_FAMILY_PROVIDERS: str = ""
    # JSON {"<provider>": {"access_token_ttl_seconds": n,
    # "refresh_idle_seconds": n, "refresh_family_max_seconds": n}} (each
    # optional). The access-token lifetime replaces the global one for that
    # provider (60..3600 s; at most 600 s for a MCP_OAUTH_BEARER_PROVIDERS
    # provider, the MCP's bearer cap); refresh lifetimes may only be shorter
    # than the global ones. Invalid values make MCP OAuth fail closed.
    # "{}" (default): global.
    MCP_OAUTH_PROVIDER_TOKEN_POLICY_JSON: str = "{}"
    # JSON {"<provider>": <max tool calls per user per day>}, the day being
    # MCP_DAILY_QUOTA_TIMEZONE's, counted on
    # the live ACL check (when a sid is forwarded) in the shared limiter
    # store. Exceeding it revokes that session's family and denies. "{}"
    # (default): off. This is the HIGH abuse trip-wire, not the everyday
    # quota: the normal daily quota (warn at 200, block at 300 calls) is
    # enforced at the MCP server, so set this well above it, e.g.
    # {"claude": 1000, "chatgpt": 1000, "gemini": 1000}.
    MCP_OAUTH_ANOMALY_DAILY_CALL_LIMIT_JSON: str = "{}"
    # IANA time zone whose midnight starts the MCP day: the abuse trip-wire
    # count, its once-a-day notifications and the "calls today" column of the
    # Connected AI sessions panel. Set it to the MCP server's
    # RENPHIL_MCP_DAILY_QUOTA_TIMEZONE so all of them share one day. An
    # unknown name makes MCP OAuth fail closed (it never falls back to UTC).
    MCP_DAILY_QUOTA_TIMEZONE: str = "Asia/Beirut"
    # Dedicated Upstash Redis for the MCP OAuth state (endpoint rate limits,
    # DPoP proof replay cache, abuse trip-wire counters). Set both to keep it
    # apart from the Hub's main UPSTASH_REDIS_REST_* database; leave both
    # empty to use the main one. Only one of the two set is a configuration
    # error: MCP OAuth fails closed until both are set or both are empty.
    MCP_OAUTH_UPSTASH_REDIS_REST_URL: str | None = None
    MCP_OAUTH_UPSTASH_REDIS_REST_TOKEN: str | None = None

    @field_validator("MCP_OAUTH_BEARER_PROVIDERS")
    @classmethod
    def _validate_bearer_providers(cls, value: str) -> str:
        from app.services.mcp_access_policy import parse_bearer_providers

        return ",".join(sorted(parse_bearer_providers(value)))

    # The hardening JSON / list settings above are deliberately NOT validated
    # here: an invalid value must not take the whole Hub down. They are
    # checked by mcp_oauth_hardening.configuration_errors (one start-up
    # ERROR naming the setting; MCP OAuth fails closed until fixed).

    @field_validator("MCP_OAUTH_SINGLE_FAMILY_PROVIDERS")
    @classmethod
    def _normalize_single_family_providers(cls, value: str) -> str:
        from app.services.mcp_oauth_hardening import parse_provider_set

        try:
            return ",".join(sorted(parse_provider_set(value, "MCP_OAUTH_SINGLE_FAMILY_PROVIDERS")))
        except ValueError:
            return value  # reported by configuration_errors; fails closed

    @model_validator(mode="after")
    def _validate_mcp_oauth_signing_key(self):
        # Only when MCP OAuth is enabled: the key must be an RSA key of at
        # least 2048 bits that can sign RS256. Raises McpOAuthKeyError (not a
        # ValueError) on purpose, so start-up fails with a short message and
        # pydantic never renders the settings (and their secrets) in an error.
        from app.services.mcp_oauth_keys import validate_signing_configuration

        validate_signing_configuration(self)
        return self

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

    # AT_F_* settings are Airtable column names. The defaults match the
    # production bases; set the env var only to point at a renamed column.

    # ── Fundraising (Total Moved & Deployed) fields ───────────────────
    AT_F_AMOUNT: str = "Amount"
    AT_F_FISCAL_YEAR: str = "Fiscal Year"
    AT_F_OPP_REC_TYPE: str = "Opportunity Record Type"
    AT_F_ACCOUNT_NAME: str = "Account Name"

    # ── Fund & Program Tracker fields ─────────────────────────────────
    AT_F_EXCLUDE_FROM_LISTS: str = "Exclude from lists"
    AT_F_EXCLUDE_FROM_REPORTING: str = "Exclude from Reporting"
    AT_F_STATUS: str = "Status"
    AT_F_FUND_STATUS: str = "Fund Status"
    AT_F_SUB_TRACK_OF: str = "Sub-Track Of"
    AT_F_SHARE_PUBLICLY: str = "Can we talk about it publicly"
    AT_F_ONBOARDING_STATUS: str = "Onboarding status"
    AT_F_ADD_TO_SHAREABLE_DOC: str = "Add to New Shareable Doc"
    AT_F_NAME: str = "Name"
    AT_F_SCOPING_PROP_OVERVIEW: str = "Scoping Proposal / Fund Overview"
    AT_F_INITIATIVE_TYPE: str = "Initiative Type"
    AT_F_FOCUS_AREAS: str = "Focus Area(s)"
    AT_F_PROGRAM_LEAD_FELLOW: str = "Program Lead/Fellow"
    AT_F_DAYS_UNTIL_DEADLINE: str = "Days Until Deadline"
    AT_F_SUBMISSION_EXTENSION: str = "Submission Extension"
    AT_F_REPORTING_LEAD: str = "Reporting Lead"
    AT_F_REPORT_COMPLETE: str = "Report Complete?"
    AT_F_FLAG_FOR_DISCUSSION: str = "Flag for Discussion?"
    AT_F_PROGRAM_NAME: str = "Program Name"
    AT_F_CHECKIN_HISTORY: str = "Check-In History"
    AT_F_CHECKIN_REPORTING_PERIOD: str = "Check-In Reporting Period"
    AT_F_CLUSTER: str = "Cluster"
    AT_F_CLUSTER_NAME: str = "Name"
    AT_F_DASHBOARD_DISPLAY: str = "Dashboard Display"
    AT_F_FOLLOWUP_INDICATED: str = "Followup Indicated"
    AT_F_DEADLINE: str = "Deadline"
    AT_F_REVIEW_UNTIL: str = "Review Until (from Check-In Reporting Period)"
    AT_F_PERIOD: str = "Period"

    # Primary-key field name shared by every Airtable table looked up by ID.
    AIRTABLE_ID_FIELD: str = "Id"

    # ── Announcements fields ──────────────────────────────────────────
    AT_F_ANN_TITLE: str = "Title"
    AT_F_ANN_CONTENT: str = "Content"
    AT_F_ANN_AUTHOR_EMAIL: str = "Author Email"
    AT_F_ANN_CATEGORY: str = "Category"
    AT_F_ANN_ATTACHMENTS: str = "Attachments"
    AT_F_ANN_REVIEWER_COMMENTS: str = "Reviewer Comments"
    AT_F_ANN_PRIORITY: str = "Priority"
    AT_F_ANN_APPROVED: str = "Approved"
    AT_F_ANN_STATUS: str = "Status"
    AT_F_ANN_PUBLISH_TIME: str = "Publish Time"
    AT_F_ANN_EXPIRATION_TIME: str = "Expiration Time"
    AT_F_ANN_APPROVED_BY: str = "Approved By"

    # ── Feedbacks fields ───────────────────────────────────────────────
    AT_F_FEEDBACK_FROM: str = "From"
    AT_F_FEEDBACK_MESSAGE: str = "Message"
    AT_F_FEEDBACK_SOURCE: str = "Source"
    AT_F_FEEDBACK_IMPRESSION: str = "Impression"
    AT_F_FEEDBACK_MESSAGE_ID: str = "Message ID"
    AT_F_FEEDBACK_QUERY: str = "Query"
    AT_F_FEEDBACK_RESPONSE: str = "Response"

    # ── Tickets fields ────────────────────────────────────────────────
    AT_F_TICKET_TITLE: str = "Title"
    AT_F_TICKET_DESCRIPTION: str = "Description"
    AT_F_TICKET_STATUS: str = "Status"
    AT_F_TICKET_ASSIGNEE: str = "Assignee"
    AT_F_TICKET_ASSIGNED_BY: str = "Assigned By"
    AT_F_TICKET_SOURCE: str = "Source"
    AT_F_TICKET_CREATED_DATE: str = "Created Date"
    AT_F_TICKET_DUE_DATE: str = "Due Date"
    AT_F_TICKET_LAST_UPDATED: str = "Last Updated"
    AT_F_TICKET_LAST_UPDATED_BY: str = "Last Updated By"
    AT_F_TICKET_COMMENTS: str = "Comments"
    AT_F_TICKET_PARENT_LINK: str = "Parent Ticket"

    # ── Grant Application Resources fields ────────────────────────────
    AT_F_GAR_DOCUMENT: str = "Document"
    AT_F_GAR_DOCUMENT_URL: str = "Document URL"
    AT_F_GAR_NOTES: str = "Notes"
    AT_F_GAR_ENTITY: str = "Entity"
    AT_F_GAR_TABS: str = "Tabs"

    # ── Finance Links fields ──────────────────────────────────────────
    AT_F_FL_DOCUMENT: str = "Document"
    AT_F_FL_DOCUMENT_URL: str = "Document URL"

    # ── Office Spaces fields ──────────────────────────────────────────
    AT_F_OS_BRANCH: str = "Branch"
    AT_F_OS_ADDRESS: str = "Address"
    AT_F_OS_DETAILS: str = "Details"

    # ── Google Docs Tabs fields ───────────────────────────────────────
    AT_F_GDT_UI_PAGE: str = "UI Page"

    # ── Quick Links fields ────────────────────────────────────────────
    AT_F_QL_ANCHOR_TEXT: str = "Anchor Text"
    AT_F_QL_URL: str = "URL"
    AT_F_QL_EMAIL: str = "Email"
    AT_F_QL_ACTION: str = "Action"
    AT_F_QL_QUICK_ACTIONS_LINK: str = "Quick Actions"

    # ── Quick Actions fields ──────────────────────────────────────────
    AT_F_QA_ACTION: str = "Action"

    # ── Partnerships Links fields ─────────────────────────────────────
    AT_F_PL_TEXT: str = "Text"
    AT_F_PL_LINK: str = "Link"
    AT_F_PL_CATEGORY: str = "Category"
    AT_F_PL_TYPE: str = "Type"

    # ── Policy Links fields ───────────────────────────────────────────
    AT_F_POL_TEXT: str = "Text"
    AT_F_POL_URL: str = "URL"

    # ── Events Quick Links fields ───────────────────────────────────
    AT_F_EQL_TITLE: str = "Title"
    AT_F_EQL_ANCHOR_TEXT: str = "Anchor Text"
    AT_F_EQL_TYPE: str = "Type"
    AT_F_EQL_URL: str = "URL"
    AT_F_EQL_EMAIL: str = "Email"

    # ── Finance Quick Links fields ──────────────────────────────────
    AT_F_FQL_ANCHOR_TEXT: str = "Anchor Text"
    AT_F_FQL_URL: str = "URL"
    AT_F_FQL_ENTITY: str = "Entity"
    AT_F_FQL_TABS: str = "Tabs"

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
    AT_F_DDL_ANCHOR_TEXT: str = "Anchor Text"
    AT_F_DDL_URL: str = "URL"
    AT_F_DDL_ENTITY: str = "Entity"
    AT_F_DDL_TABS: str = "Tabs"

    # ── Board Member List fields ─────────────────────────────────────
    AT_F_BM_TITLE: str = "Title"
    AT_F_BM_FULL_NAME: str = "Full Name"
    AT_F_BM_ROLE: str = "Role"
    AT_F_BM_ORGANIZATION: str = "Organization"
    AT_F_BM_CONTACT: str = "Contact"
    AT_F_BM_ENTITY: str = "Entity"
    AT_F_BM_TABS: str = "Tabs"
    # ── Organization Info fields ────────────────────────────────
    AT_F_OI_TITLE: str = "Title"
    AT_F_OI_CONTENT: str = "Content"
    AT_F_OI_ENTITY: str = "Entity"
    AT_F_OI_TABS: str = "Tabs"

    # ── Onboarding Checklist fields ──────────────────────────────────
    AT_F_OC_MASTER_LIST_FUNDS_SUBPROGRAMS: str = "Master List of Funds & Sub-Programs"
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

    # ── 2-way sync: writing to Airtable (plan_airtable_two_way_sync §5.2;
    #    on the middleware since plan_airtable_middleware §5) ──
    # Every write goes through the middleware (the sink module of
    # services/airtable_sync/); its field names and the Origin value "Hub" are
    # code constants. Dev, Sandbox and prod reach the SAME Airtable tables, so each
    # switch is off unless set to true: with a switch off (or
    # AIRTABLE_MIDDLEWARE_WRITES off) the writer reads and validates but
    # never writes, and reports the operation as simulated.
    AIRTABLE_SYNC_WRITE_SCOPES: bool = False  # clusters, programs, cluster links
    AIRTABLE_SYNC_WRITE_USERS: bool = False  # new Users rows (HR fields are never written)
    AIRTABLE_SYNC_WRITE_PROGRAM_ROLES: bool = False  # Program Roles cells, new and deleted rows
    # 2W-9A (§5.17): the additions one run may send per table (simulated ones
    # count too); the rest wait for the next run. 0 = a run sends none.
    AIRTABLE_SYNC_AUTO_ADD_MAX: int = 25
    # (The write-target, bridge, write-key, Origin and move settings of the
    # direct 2-way writer are gone: `extra="ignore"` lets an environment that
    # still sets them boot.)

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

    # ── Airtable field IDs (plan_airtable_field_ids_2026-11-26.md F15) ──
    # While on, the server converts a widget's saved field NAMES to field
    # IDs (`sync_field_ids`) and the canvas save translates names from old
    # tabs to any ID `fieldNames` knows. OFF by default and kept off until
    # the frontend that understands IDs is deployed (§6, deploy order): the
    # old frontend would show `fldXXX`. Off, nothing is converted, but
    # `fieldNames` is still kept current. Turning it off again stops new
    # conversions; it does not turn IDs back into names (F16: the reverse
    # script, FI-5). Read where used, never captured at import.
    AIRTABLE_FIELD_ID_CONVERSION: bool = False
    # The field-ID hook in POST /data/airtable/cache/refresh (FI-5,
    # design_airtable_field_ids_fi5_refresh_hook_2026-12-01.md §3): after
    # each widget's cache warm, keep its `fieldNames` current and, while
    # AIRTABLE_FIELD_ID_CONVERSION is on, convert it (the hook follows that
    # flag like every other trigger). Off: the refresh behaves exactly as
    # before FI-5; reads and config saves keep their own triggers. Read
    # where used, never captured at import.
    AIRTABLE_FIELD_ID_SYNC_ON_REFRESH: bool = True
    # The hook re-reads a widget's cached field list live (its own token)
    # once the list is older than this, so a renamed field's new name shows
    # within about this long plus one refresh pass, whatever
    # AIRTABLE_SCHEMA_CACHE_TTL_SECONDS is. Only for a widget with a
    # `fieldNames` record. 0 re-reads on every pass (for a live test only:
    # one schema call per base per pass).
    AIRTABLE_FIELD_LIST_MAX_AGE_SECONDS: int = 3600

    # ── Airtable widget token encryption (plan_airtable_pat_encryption_2026-12-08.md) ──
    # Comma-separated AES-256 keys (32 random bytes, url-safe base64: 44
    # characters ending in "="), one set per environment (D1). The cipher is
    # AES-256-GCM (D2, see app/helpers/secret_box.py). The first key encrypts new widget tokens, every key
    # decrypts (D2: add a new key first to rotate). Empty or unset = no key:
    # new tokens are stored in clear, allowed only while
    # AIRTABLE_PAT_ALLOW_CLEAR is on. A malformed entry fails the boot.
    # Read through `app.helpers.secret_box` at call time, never captured at
    # import. Never log this value.
    AIRTABLE_PAT_ENCRYPTION_KEYS: str | None = None
    # While on, a widget token stored in clear is read as is and, with no key
    # set, new tokens are stored in clear (D5). Turned off per environment
    # after its migration; off requires a key (the boot fails without one).
    AIRTABLE_PAT_ALLOW_CLEAR: bool = True

    @property
    def airtable_pat_encryption_keys(self) -> list[str]:
        """Parsed AIRTABLE_PAT_ENCRYPTION_KEYS: stripped, empty entries dropped."""
        return parse_encryption_key_list(self.AIRTABLE_PAT_ENCRYPTION_KEYS)

    @model_validator(mode="after")
    def _check_airtable_pat_encryption(self) -> "Settings":
        # Messages name the setting and the entry's position, never the
        # value or any part of it.
        keys = self.airtable_pat_encryption_keys
        for index, key in enumerate(keys):
            if not _is_encryption_key(key):
                position = _ORDINALS[index] if index < len(_ORDINALS) else f"number {index + 1}"
                raise ValueError(
                    f"AIRTABLE_PAT_ENCRYPTION_KEYS: the {position} key is not a valid "
                    "AES-256 key (expected 32 random bytes in url-safe base64: 44 "
                    "characters ending in \"=\")"
                )
        if not keys and not self.AIRTABLE_PAT_ALLOW_CLEAR:
            raise ValueError(
                "AIRTABLE_PAT_ENCRYPTION_KEYS is required once clear tokens are no longer "
                "allowed (AIRTABLE_PAT_ALLOW_CLEAR=false)"
            )
        return self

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

    # How long a widget remembers that a field it names was confirmed
    # DELETED in Airtable (plan_airtable_field_ids §4.4). Much longer than
    # AIRTABLE_CACHE_NEGATIVE_TTL_SECONDS, which is how long "there after
    # all" is remembered: a deletion rarely reverses, and forgetting it
    # every minute meant a widget went back to a wrong number (a Metric sum
    # of 0) whenever the next schema read failed. Longer than the cache
    # refresh hook's hourly pass, so each pass's fresh list renews it. It ends early as
    # soon as any field list has the field again (restored from Airtable's
    # trash) or an editor removes the reference.
    AIRTABLE_DELETED_FIELD_MEMORY_SECONDS: int = 21_600   # 6h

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
    # Send flow blueprint / Task Flow changes to the Agent as they commit
    # (app/services/task_flow_knowledge_sync.py). Off: only the Agent's
    # periodic reconciliation updates them.
    TASK_FLOW_KNOWLEDGE_SYNC_ENABLED: bool = True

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

    @property
    def is_local_or_debug(self) -> bool:
        """Local development: ``DEBUG=true`` or ``HUB_ENVIRONMENT=local``."""
        return bool(self.DEBUG) or self.hub_environment == "local"

    # ══════════════════════════════════════════════════════════════════
    # Reverse proxies
    # ══════════════════════════════════════════════════════════════════
    # Comma-separated CIDRs (or bare addresses) of the reverse proxies in
    # front of the API. When set, `X-Forwarded-For` is honoured only when
    # the direct peer is inside one of them, walking the header right to
    # left past trusted hops. Empty (the default) keeps the historical
    # behaviour: the right-most `X-Forwarded-For` entry from ANY peer, which
    # a client that can reach the API directly can spoof; a startup warning
    # is logged outside local/debug. An invalid entry fails validation.
    # With MCP OAuth enabled the list must also be precise (same rule as the
    # MCP server's RENPHIL_MCP_TRUSTED_PROXY_CIDRS): strict CIDRs (host bits
    # set is an error) no broader than /16 IPv4 or /48 IPv6, loopback
    # exempt; otherwise MCP OAuth fails closed with a start-up ERROR (the
    # rest of Hub is unaffected). A trusted proxy must send ONE combined
    # X-Forwarded-For line: more than one line means "address unknown".
    TRUSTED_PROXY_CIDRS: str = ""

    @field_validator("TRUSTED_PROXY_CIDRS")
    @classmethod
    def _validate_trusted_proxy_cidrs(cls, value: str) -> str:
        _parse_cidrs(value)
        return value

    @property
    def trusted_proxy_networks(self) -> tuple[IPNetwork, ...]:
        return _parse_cidrs(self.TRUSTED_PROXY_CIDRS)


_SETTINGS_CACHE: tuple[int, Settings] | None = None
_SETTINGS_LOCK = threading.Lock()


def get_settings() -> Settings:
    """Return the application settings, cached for the current environment.

    Building ``Settings`` parses the environment and ``.env`` and runs every
    validator (~40 ms), and OAuth requests call this several times each: the
    2026-12-01 load test capped the OAuth endpoints at 1-11 requests/s and a
    burst of 2,000 JWKS requests left the Hub unresponsive. The instance is
    reused while ``os.environ`` is unchanged and rebuilt when it changes, so
    code and tests that set environment variables still see them. ``.env``
    edits need a restart, as before for any running process.
    """
    global _SETTINGS_CACHE
    key = hash(frozenset(os.environ.items()))
    cached = _SETTINGS_CACHE
    if cached is not None and cached[0] == key:
        return cached[1]
    with _SETTINGS_LOCK:
        cached = _SETTINGS_CACHE
        if cached is not None and cached[0] == key:
            return cached[1]
        settings = Settings()  # type: ignore[call-arg]
        _SETTINGS_CACHE = (key, settings)
        return settings
