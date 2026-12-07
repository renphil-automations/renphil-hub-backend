"""Keep RenPhil Knowledge in step with flow blueprints and Task Flows.

Service functions *mark* the documents a write affects while its transaction
is open (``mark_flows``, ``mark_blueprints``, ``mark_flow_deleted``,
``mark_blueprint_deleted``). Marks live on the SQLAlchemy session: a commit
sends them to the Agent, a rollback drops them, so a refused or failed write
never changes the knowledge base.

Sending happens off the request thread: the documents are rebuilt from
committed state in a fresh session and posted to the Agent's
``POST /task_flows/events`` (``AGENT_API_URL``, ``X-Sync-Token``) with a few
retries. The Agent queues them durably and re-reads each document from
``GET /data/task-flows/knowledge/documents/{document_id}`` before indexing,
so concurrent or out-of-order events still end with the latest state. If the
Agent is unreachable, its periodic reconciliation against
``GET /data/task-flows/knowledge/manifest`` repairs the index; a lost event
delays an update, it never leaves a deleted or revoked flow searchable for
longer than that interval.

Anything that changes a flow — the Task Flow UI, blueprint propagation, and
the coming task-status webhook — goes through ``task_flow_service``, which
marks the flow, so no caller needs to remember to trigger ingestion.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config import get_settings

logger = logging.getLogger(__name__)

_PENDING_KEY = "task_flow_knowledge_pending"
# Same values as task_flow_knowledge_documents, which can't be imported at
# module load: it builds on task_flow_service, which imports this module.
TASK_FLOW = "task_flow"
FLOW_BLUEPRINT = "flow_blueprint"
_SEND_ATTEMPTS = 3
_SEND_RETRY_BASE_SECONDS = 1.0
_EVENTS_PER_REQUEST = 100
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="task-flow-knowledge")
_executor_guard = threading.Lock()

# ``(pending events) -> None``; replaced in tests to observe what a commit sends.
Dispatcher = Callable[[list[dict[str, Any]]], None]


def _document_id(document_type: str, object_id: int) -> str:
    return f"{document_type}:{int(object_id)}"


def _pending(db: Session) -> dict[str, dict[str, Any]]:
    return db.info.setdefault(_PENDING_KEY, {})


def _mark(db: Session, document_id: str, entry: dict[str, Any]) -> None:
    pending = _pending(db)
    current = pending.get(document_id)
    # A delete always wins; between upserts, the first trigger names the event.
    if current is not None and (current["operation"] == "delete" or entry["operation"] == "upsert"):
        return
    pending[document_id] = entry


def mark_flows(db: Session, flow_ids: Iterable[int | None], trigger: str) -> None:
    """Flows whose document changes in this transaction."""
    for flow_id in flow_ids:
        if flow_id is not None:
            _mark(
                db,
                _document_id(TASK_FLOW, flow_id),
                {"document_type": TASK_FLOW, "object_id": int(flow_id),
                 "operation": "upsert", "trigger": trigger},
            )


def mark_blueprints(
    db: Session,
    blueprint_ids: Iterable[int | None],
    trigger: str,
    *,
    with_flows: bool = True,
) -> None:
    """Blueprints whose document changes; with ``with_flows`` also every flow
    of them (a flow document shows its blueprint's title, version and
    categories, and edits applied to existing flows reach their tasks)."""
    ids = [int(i) for i in blueprint_ids if i is not None]
    for blueprint_id in ids:
        _mark(
            db,
            _document_id(FLOW_BLUEPRINT, blueprint_id),
            {"document_type": FLOW_BLUEPRINT, "object_id": blueprint_id,
             "operation": "upsert", "trigger": trigger},
        )
    if with_flows and ids:
        from app.db_v2.models.task_flow import TaskFlowV2

        flow_ids = [
            row[0] for row in db.query(TaskFlowV2.id).filter(TaskFlowV2.flow_blueprint_id.in_(ids)).all()
        ]
        mark_flows(db, flow_ids, "blueprint_change_applied")


def mark_flow_deleted(db: Session, flow: Any, trigger: str = "deleted") -> None:
    """Call before the flow's rows are deleted: the event names its component and blueprint."""
    _mark(
        db,
        _document_id(TASK_FLOW, flow.id),
        {
            "document_type": TASK_FLOW,
            "object_id": int(flow.id),
            "operation": "delete",
            "trigger": trigger,
            "component_id": flow.component_id,
            "flow_blueprint_id": flow.flow_blueprint_id,
        },
    )


def mark_blueprint_deleted(db: Session, blueprint: Any) -> None:
    """Call before the blueprint is deleted; its flows are marked separately."""
    _mark(
        db,
        _document_id(FLOW_BLUEPRINT, blueprint.id),
        {
            "document_type": FLOW_BLUEPRINT,
            "object_id": int(blueprint.id),
            "operation": "delete",
            "trigger": "deleted",
            "root_blueprint_id": blueprint.root_blueprint_id or blueprint.id,
            "version": blueprint.version or 1,
        },
    )


def pending_document_ids(db: Session) -> dict[str, str]:
    """``document_id -> operation`` marked in the open transaction (tests, logs)."""
    return {doc_id: entry["operation"] for doc_id, entry in db.info.get(_PENDING_KEY, {}).items()}


# ---------------------------------------------------------
# Commit / rollback hooks
# ---------------------------------------------------------


def _send_in_background(events: list[dict[str, Any]]) -> None:
    with _executor_guard:
        _executor.submit(_build_and_send, events)


_dispatcher: Dispatcher = _send_in_background


def set_dispatcher(dispatcher: Dispatcher | None) -> Dispatcher:
    """Swap the commit dispatcher (``None`` restores the default); returns the previous one."""
    global _dispatcher
    previous = _dispatcher
    _dispatcher = dispatcher or _send_in_background
    return previous


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    pending = session.info.pop(_PENDING_KEY, None)
    if not pending:
        return
    marked = [{"document_id": doc_id, **entry} for doc_id, entry in pending.items()]
    try:
        _dispatcher(marked)
    except Exception:
        # Never fail a committed user write because the knowledge update could
        # not be scheduled; reconciliation repairs the index.
        logger.exception("[task_flow_knowledge] could not schedule %d update(s)", len(marked))


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)


# ---------------------------------------------------------
# Sending
# ---------------------------------------------------------


def build_events(db: Session, marked: list[dict[str, Any]], *, occurred_at: datetime | None = None) -> list[dict[str, Any]]:
    """Turn marks into Agent events from the committed state in ``db``.

    An upsert whose object is gone by now is dropped: the write that removed
    it sends its own delete event."""
    from app.services import task_flow_knowledge_documents as documents

    events: list[dict[str, Any]] = []
    flows = {m["object_id"]: m for m in marked if m["document_type"] == TASK_FLOW and m["operation"] == "upsert"}
    blueprints = {
        m["object_id"]: m for m in marked if m["document_type"] == FLOW_BLUEPRINT and m["operation"] == "upsert"
    }
    for flow_id, document in documents.build_flow_documents(db, flows, occurred_at=occurred_at).items():
        document["trigger"] = flows[flow_id]["trigger"]
        events.append(document)
    for blueprint_id, document in documents.build_blueprint_documents(db, blueprints, occurred_at=occurred_at).items():
        document["trigger"] = blueprints[blueprint_id]["trigger"]
        events.append(document)
    for mark in marked:
        if mark["operation"] != "delete":
            continue
        events.append(
            documents.delete_document(
                mark["document_type"],
                object_id=mark["object_id"],
                trigger=mark["trigger"],
                occurred_at=occurred_at,
                component_id=mark.get("component_id"),
                flow_blueprint_id=mark.get("flow_blueprint_id"),
                root_blueprint_id=mark.get("root_blueprint_id"),
                version=mark.get("version"),
            )
        )
    return events


def _agent_target() -> tuple[str, str] | None:
    settings = get_settings()
    if not getattr(settings, "TASK_FLOW_KNOWLEDGE_SYNC_ENABLED", True):
        return None
    base_url = (settings.AGENT_API_URL or "").strip().rstrip("/")
    token = (settings.AGENT_SYNC_TOKEN or "").strip()
    if not base_url or not token:
        return None
    return base_url, token


def send_events(events: list[dict[str, Any]], *, client: httpx.Client | None = None) -> bool:
    """POST events to the Agent; True when every batch was accepted."""
    target = _agent_target()
    if target is None:
        logger.info("[task_flow_knowledge] Agent not configured; %d event(s) left to reconciliation", len(events))
        return False
    base_url, token = target
    owns_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        for start in range(0, len(events), _EVENTS_PER_REQUEST):
            batch = events[start : start + _EVENTS_PER_REQUEST]
            for attempt in range(1, _SEND_ATTEMPTS + 1):
                try:
                    response = http.post(
                        f"{base_url}/task_flows/events",
                        headers={"X-Sync-Token": token},
                        json={"events": batch},
                    )
                    if response.status_code < 400:
                        break
                    retryable = response.status_code >= 500 or response.status_code == 429
                    logger.warning(
                        "[task_flow_knowledge] Agent refused %d event(s): HTTP %s (attempt %d/%d)",
                        len(batch), response.status_code, attempt, _SEND_ATTEMPTS,
                    )
                    if not retryable:
                        return False
                except httpx.HTTPError as exc:
                    logger.warning(
                        "[task_flow_knowledge] Agent unreachable for %d event(s): %s (attempt %d/%d)",
                        len(batch), type(exc).__name__, attempt, _SEND_ATTEMPTS,
                    )
                if attempt == _SEND_ATTEMPTS:
                    return False
                time.sleep(_SEND_RETRY_BASE_SECONDS * (2 ** (attempt - 1)))
        logger.info(
            "[task_flow_knowledge] sent %d event(s): %s",
            len(events), ", ".join(f"{e['operation']} {e['document_id']}" for e in events),
        )
        return True
    finally:
        if owns_client:
            http.close()


def _build_and_send(marked: list[dict[str, Any]]) -> None:
    if _agent_target() is None:
        logger.info("[task_flow_knowledge] Agent not configured; %d update(s) left to reconciliation", len(marked))
        return
    from app.db_v2.database import SessionLocalV2

    try:
        db = SessionLocalV2()
        try:
            events = build_events(db, marked)
        finally:
            db.close()
        if events:
            send_events(events)
    except Exception:
        logger.exception("[task_flow_knowledge] update of %d document(s) failed", len(marked))
