"""Private reads the Agent uses to index flow blueprints and Task Flows.

* ``GET /data/task-flows/knowledge/documents/{document_id}`` — the current
  document (``task_flow:<id>`` / ``flow_blueprint:<id>``), 404 once deleted.
* ``GET /data/task-flows/knowledge/manifest`` — every current document id
  with its content fingerprint, for the Agent's periodic reconciliation.

Both are viewer-independent and authenticated only by the Agent's shared
``X-Sync-Token``; who may *see* a document is decided per user at query time
by ``POST /data/agent/access/task-flow-documents``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy.orm import Session

from app.db_v2.database import get_db_v2
from app.services import task_flow_knowledge_documents as documents
from app.services.agent_identity import require_agent_sync_token

router = APIRouter(prefix="/data/task-flows/knowledge", tags=["Task Flow knowledge"])


def _consistent_snapshot(db: Session) -> None:
    """Read a document's rows from one snapshot, so a write committed mid-build
    can't produce a mix of before and after. PostgreSQL only; the Neon pooler
    keeps transaction-level settings."""
    if db.get_bind().dialect.name == "postgresql":
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})


@router.get("/documents/{document_id}", include_in_schema=False)
def get_document(
    document_id: str = Path(..., max_length=64),
    _service_auth: None = Depends(require_agent_sync_token),
    db: Session = Depends(get_db_v2),
) -> dict:
    if documents.parse_document_id(document_id) is None:
        raise HTTPException(status_code=422, detail="Unknown document id.")
    _consistent_snapshot(db)
    document = documents.build_document(db, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    return document


@router.get("/manifest", include_in_schema=False)
def get_manifest(
    _service_auth: None = Depends(require_agent_sync_token),
    db: Session = Depends(get_db_v2),
) -> dict:
    _consistent_snapshot(db)
    entries = documents.manifest(db)
    return {"schema_version": documents.SCHEMA_VERSION, "count": len(entries), "documents": entries}
