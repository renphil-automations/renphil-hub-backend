"""Stage 1 registry maintenance for external URLs authored in Hub components.

This module never downloads a URL or writes to Qdrant. It only makes the
PostgreSQL work queue accurately reflect committed Hub component content.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from sqlalchemy import inspect as sqlalchemy_inspect
from sqlalchemy.orm import Session

from app.config import get_settings
from app.services.external_resource_policy import resource_policy
from app.db_v2.models.component import ComponentV2
from app.db_v2.models.content_link import ComponentLinkMapV2, ContentLinkV2
from app.db_v2.models.page_content import PageContentV2


_URL_PATTERN = re.compile(r"https?://[^\s<>\]})\"']+", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?"
# Airtable-backed widgets already index their approved live-data content
# through the Airtable ingestion path. Their configuration URLs are not Hub
# authored external resources and must never enter this registry.
_EXCLUDED_COMPONENT_TYPES = frozenset({"airtable", "airtable_metric", "chart"})
# Schema added for the external worker by
# ``python -m scripts.setup_external_worker_operations`` (additive, idempotent;
# see app/db_v2/external_worker_schema.py). There is no Alembic revision for it.
RETRY_BACKOFF_COLUMNS = ("failure_count", "next_attempt_at")
SOURCE_VALIDATOR_COLUMNS = ("source_etag", "source_modified")
WORKER_HISTORY_TABLES = ("content_link_events", "external_worker_runs")
_retry_backoff_columns_confirmed = False
_worker_history_confirmed = False
_retry_backoff_warning_logged = False
logger = logging.getLogger(__name__)


def _inspect_worker_schema(db: Session) -> tuple[bool, bool]:
    inspector = sqlalchemy_inspect(db.connection())
    columns = {column["name"] for column in inspector.get_columns("content_links")}
    backoff = all(name in columns for name in RETRY_BACKOFF_COLUMNS)
    history = backoff and all(name in columns for name in SOURCE_VALIDATOR_COLUMNS) and all(
        inspector.has_table(table) for table in WORKER_HISTORY_TABLES
    )
    return backoff, history


def _check_worker_schema(db: Session) -> tuple[bool, bool]:
    """(backoff columns, full worker history schema), positive answers cached.

    A missing migration is re-checked on each call, so applying it needs no
    backend restart; the Hub keeps working meanwhile and hides these details.
    """
    global _retry_backoff_columns_confirmed, _worker_history_confirmed, _retry_backoff_warning_logged
    if _worker_history_confirmed:
        return True, True
    try:
        backoff, history = _inspect_worker_schema(db)
    except Exception:
        logger.warning("Could not inspect the external-worker registry schema.", exc_info=True)
        return _retry_backoff_columns_confirmed, False
    _retry_backoff_columns_confirmed = _retry_backoff_columns_confirmed or backoff
    _worker_history_confirmed = history
    if not history and not _retry_backoff_warning_logged:
        _retry_backoff_warning_logged = True
        logger.warning(
            "The external-worker schema is not fully applied (needs %s, %s and tables %s). Run "
            "'python -m scripts.setup_external_worker_operations --expected-host <host> "
            "--expected-database <database>'; retry details and worker history are hidden until then.",
            ", ".join(RETRY_BACKOFF_COLUMNS), ", ".join(SOURCE_VALIDATOR_COLUMNS), ", ".join(WORKER_HISTORY_TABLES),
        )
    return _retry_backoff_columns_confirmed or backoff, history


def retry_backoff_columns_available(db: Session) -> bool:
    """Whether content_links has the worker backoff columns."""
    return _check_worker_schema(db)[0]


def worker_history_available(db: Session) -> bool:
    """Whether the worker run log and per-resource history tables exist."""
    return _check_worker_schema(db)[1]


_policy_schema_confirmed = False


def _policy_columns_available(db: Session) -> bool:
    global _policy_schema_confirmed
    if not _policy_schema_confirmed:
        columns = {column["name"] for column in sqlalchemy_inspect(db.connection()).get_columns("content_links")}
        _policy_schema_confirmed = {"ingestion_supported", "ingestion_block_reason"}.issubset(columns)
    return _policy_schema_confirmed


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _urls(value: object, path: str = "$") -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        for match in _URL_PATTERN.finditer(value):
            yield match.group(0).rstrip(_TRAILING_PUNCTUATION), path
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _urls(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _urls(item, f"{path}.{key}")


def _internal_hosts() -> set[str]:
    try:
        origins = get_settings().ALLOWED_ORIGINS
    except Exception:
        return set()
    hosts: set[str] = set()
    for origin in origins:
        try:
            host = (urlsplit(str(origin)).hostname or "").lower()
        except ValueError:
            host = ""
        if host:
            hosts.add(host)
    return hosts


# Google file and folder IDs, as accepted by the external worker.
_GOOGLE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,}$")
_GOOGLE_DRIVE_HOSTS = frozenset({"drive.google.com", "www.drive.google.com"})
_GOOGLE_DOCS_HOSTS = frozenset({"docs.google.com"})
_GOOGLE_DOCS_KINDS = frozenset({"document", "spreadsheets", "presentation"})
# Registry keys that Hub component saves never produce (they keep a fragment):
# worker-owned folder children use "#hub-folder-<parent id>" and links retired
# by scripts/merge_duplicate_drive_links.py use "#hub-merged-into-<id>".
_RESERVED_KEY_MARKERS = ("#hub-folder-", "#hub-merged-into-")


def _google_canonical_url(host: str, path: str, query: str) -> str | None:
    """One registry key per Google file or folder, or None for other URLs.

    Canonical forms (the file/folder ID is kept verbatim; it is case-sensitive):
      Drive file:   https://drive.google.com/file/d/<ID>/view
                    (/file/d/<ID>/edit|view|preview..., /open?id=<ID>, /uc?id=<ID>)
      Drive folder: https://drive.google.com/drive/folders/<ID>
      Docs/Sheets/Slides keep their kind:
                    https://docs.google.com/{document|spreadsheets|presentation}/d/<ID>/edit
    Account selectors (/u/<n>/), sharing parameters (?usp=...), and trailing
    actions are not part of the resource identity. The Drive file form matches
    the worker's folder-child rows ("<form>#hub-folder-<parent>").
    """
    parts = [part for part in path.split("/") if part]
    # Drop account selectors such as /u/0/ wherever Google places them.
    cleaned: list[str] = []
    index = 0
    while index < len(parts):
        if parts[index] == "u" and index + 1 < len(parts) and parts[index + 1].isdigit():
            index += 2
            continue
        cleaned.append(parts[index])
        index += 1
    parts = cleaned

    def valid(candidate: str | None) -> str | None:
        return candidate if candidate and _GOOGLE_ID_PATTERN.fullmatch(candidate) else None

    if host in _GOOGLE_DRIVE_HOSTS:
        if len(parts) >= 3 and parts[:2] == ["file", "d"] and valid(parts[2]):
            return f"https://drive.google.com/file/d/{parts[2]}/view"
        if parts and parts[0] == "drive" and "folders" in parts:
            position = parts.index("folders") + 1
            folder_id = valid(parts[position]) if position < len(parts) else None
            if folder_id:
                return f"https://drive.google.com/drive/folders/{folder_id}"
            return None
        if parts in (["open"], ["uc"]):
            ids = parse_qs(query).get("id") or []
            file_id = valid(ids[0]) if len(ids) == 1 else None
            if file_id:
                return f"https://drive.google.com/file/d/{file_id}/view"
        return None
    if host in _GOOGLE_DOCS_HOSTS:
        if len(parts) >= 3 and parts[0] in _GOOGLE_DOCS_KINDS and parts[1] == "d" and valid(parts[2]):
            return f"https://docs.google.com/{parts[0]}/d/{parts[2]}/edit"
    return None


def _normalized_url(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        return None
    if port is None:
        google = _google_canonical_url(host, parsed.path, parsed.query)
        if google is not None:
            return google
    # A fragment only points to a location inside the same resource; it must
    # not create a second external-document work item.
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, ""))


def canonical_registry_key(stored_normalized_url: str) -> str | None:
    """The key a stored ``content_links.normalized_url`` maps to today.

    Returns None for worker folder children and merged-away rows: those keys
    are intentionally distinct and must never be merged with authored links.
    """
    if any(marker in stored_normalized_url for marker in _RESERVED_KEY_MARKERS):
        return None
    return _normalized_url(stored_normalized_url)


def _google_resource_id(key: str) -> str | None:
    """The Google ID inside a canonical Google key produced above."""
    try:
        parsed = urlsplit(key)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in _GOOGLE_DRIVE_HOSTS | _GOOGLE_DOCS_HOSTS or _google_canonical_url(host, parsed.path, parsed.query) != key:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    return parts[2] if parts[:1] != ["drive"] else parts[-1]


def _find_registry_row(db: Session, key: str) -> ContentLinkV2 | None:
    """Find the row for a canonical key, including rows stored before
    Google URL canonicalization (until merge_duplicate_drive_links runs).

    Prefers a live row, then the row already holding the canonical key, then
    the oldest. Worker folder children are never returned.
    """
    exact = db.query(ContentLinkV2).filter(ContentLinkV2.normalized_url == key).first()
    if exact is not None and not exact.deleted:
        return exact
    candidates = [exact] if exact is not None else []
    resource_id = _google_resource_id(key)
    if resource_id is not None:
        candidates.extend(
            row
            for row in db.query(ContentLinkV2)
            .filter(ContentLinkV2.normalized_url.contains(resource_id, autoescape=True), ContentLinkV2.normalized_url != key)
            .all()
            if canonical_registry_key(row.normalized_url) == key
        )
    if not candidates:
        return None
    return min(candidates, key=lambda row: (bool(row.deleted), row.normalized_url != key, row.id))


def _component_content(db: Session, component: ComponentV2) -> object:
    if component.page_content_id is None:
        return None
    row = db.query(PageContentV2).filter(PageContentV2.id == component.page_content_id).first()
    return row.content if row is not None else None


def _remove_component_link_maps(db: Session, component_id: int) -> int:
    """Remove a component's registry associations and tombstone new orphans."""
    now = _now()
    link_ids = [
        row.link_id
        for row in db.query(ComponentLinkMapV2)
        .filter(ComponentLinkMapV2.component_id == component_id)
        .all()
    ]
    removed = (
        db.query(ComponentLinkMapV2)
        .filter(ComponentLinkMapV2.component_id == component_id)
        .delete(synchronize_session=False)
    )
    db.flush()
    for link_id in link_ids:
        if db.query(ComponentLinkMapV2).filter(ComponentLinkMapV2.link_id == link_id).first() is None:
            link = db.query(ContentLinkV2).filter(ContentLinkV2.id == link_id).first()
            if link is not None:
                link.deleted = True
                link.deleted_at = now
                link.acl_refresh_required = True
                link.updated_at = now
    return removed


def sync_component_links(db: Session, component: ComponentV2) -> int:
    """Upsert current external links and soft-delete links no longer authored.

    The caller owns the transaction. This must run before the component write
    commits so a successful save and its registry state are atomic.
    """
    if (component.type or "").strip().lower() in _EXCLUDED_COMPONENT_TYPES:
        # A previously registered widget may be converted to an Airtable
        # component, or older builds may already have captured its source URL.
        # Remove those associations on save rather than letting stale entries
        # appear for administrators or reach the external worker.
        _remove_component_link_maps(db, component.id)
        return 0

    authored = {
        "title": component.title,
        "description": component.description,
        "props": component.props,
        "content": _component_content(db, component),
    }
    if (component.type or "").strip().lower() == "form":
        # Form configuration is only used for embedding. Legacy page content
        # may still contain embed URLs or a pending form configuration.
        authored = {"title": component.title, "description": component.description}
    internal_hosts = _internal_hosts()
    found: dict[str, dict[str, Any]] = {}
    for url, path in _urls(authored):
        normalized = _normalized_url(url)
        if normalized is None:
            continue
        try:
            host = (urlsplit(normalized).hostname or "").lower()
        except ValueError:
            continue
        if host in internal_hosts:
            continue
        current = found.setdefault(normalized, {"url": url, "paths": []})
        current["paths"].append(path)

    existing_maps = db.query(ComponentLinkMapV2).filter(ComponentLinkMapV2.component_id == component.id).all()
    # Key mapped rows by today's canonical form so a row stored under an older
    # spelling of the same Google file keeps its administrator decision. If two
    # older rows collapse to one key, the extra one keeps its mapping while the
    # URL is still authored; scripts/merge_duplicate_drive_links.py resolves it.
    existing: dict[str, ContentLinkV2] = {}
    legacy_duplicates: list[tuple[str, ContentLinkV2]] = []
    mapped_rows = db.query(ContentLinkV2).join(ComponentLinkMapV2, ComponentLinkMapV2.link_id == ContentLinkV2.id).filter(ComponentLinkMapV2.component_id == component.id).all()
    for row in sorted(mapped_rows, key=lambda item: item.id):
        key = canonical_registry_key(row.normalized_url) or row.normalized_url
        held = existing.get(key)
        if held is None:
            existing[key] = row
        elif held.normalized_url != key and row.normalized_url == key:
            existing[key] = row
            legacy_duplicates.append((key, held))
        else:
            legacy_duplicates.append((key, row))
    now = _now()
    policy_ready = _policy_columns_available(db)
    for normalized, item in found.items():
        row = existing.pop(normalized, None)
        if row is None:
            row = _find_registry_row(db, normalized)
        if row is None:
            row = ContentLinkV2(
                normalized_url=normalized,
                url=str(item["url"]),
                provider="Pending detection",
                resource_type="Pending detection",
                created_at=now,
            )
            db.add(row)
        else:
            # The worker owns the detected provider and MIME-derived type. A
            # component edit may update the authored spelling of a URL but
            # must never erase worker results.
            row.url = str(item["url"])
        if policy_ready and (row.id is None or row.ingestion_supported is None):
            policy = resource_policy(row.url, row.resource_type, row.reason)
            row.ingestion_supported = policy.supported
            row.ingestion_block_reason = policy.reason if policy.supported is False else None
        row.deleted = False
        row.deleted_at = None
        row.acl_refresh_required = True
        row.updated_at = now
        if not any(mapping.link_id == row.id for mapping in existing_maps):
            db.flush()
            db.add(ComponentLinkMapV2(component_id=component.id, link_id=row.id))

    stale = list(existing.values()) + [row for key, row in legacy_duplicates if key not in found]
    for row in stale:
        db.query(ComponentLinkMapV2).filter(ComponentLinkMapV2.component_id == component.id, ComponentLinkMapV2.link_id == row.id).delete(synchronize_session=False)
        if db.query(ComponentLinkMapV2).filter(ComponentLinkMapV2.link_id == row.id).first() is None:
            row.deleted = True; row.deleted_at = now; row.acl_refresh_required = True; row.updated_at = now
    return len(found)


def mark_component_links_deleted(db: Session, component_id: int) -> int:
    """Preserve deletion work for the future external-resource worker."""
    return _remove_component_link_maps(db, component_id)


def mark_components_acl_refresh(db: Session, component_ids: Iterable[int]) -> int:
    """Queue linked resources for metadata/ACL reconciliation after a grant change."""
    ids = sorted({int(component_id) for component_id in component_ids})
    if not ids:
        return 0
    link_ids = [
        link_id
        for (link_id,) in (
            db.query(ComponentLinkMapV2.link_id)
            .filter(ComponentLinkMapV2.component_id.in_(ids))
            .distinct()
            .all()
        )
    ]
    if not link_ids:
        return 0
    return (
        db.query(ContentLinkV2)
        .filter(ContentLinkV2.id.in_(link_ids), ContentLinkV2.deleted.is_(False))
        .update({
            ContentLinkV2.acl_refresh_required: True,
            ContentLinkV2.updated_at: _now(),
        }, synchronize_session=False)
    )
