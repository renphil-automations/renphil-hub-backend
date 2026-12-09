"""Server-side re-index requests to the Agent
(plan_airtable_field_ids_2026-11-26.md §4.5, "Agent"; owner 2026-11-30).

Until now the Agent re-indexed a component only when the BROWSER queued the
receipts (`search_updates`) of a save: `POST /knowledge/jobs`
(`routers/knowledge.py`) forwards them to the Agent's `/page_content/jobs`,
and the Agent then re-reads the component (for an Airtable widget,
`/airtable/component/{link}/index-snapshot`). A server-side write has no
browser to do that. After the field-ID conversion a rename writes only
`fieldNames`, yet it changes the names the Agent indexes rows under, so the
server queues the re-index itself, on the same Agent endpoint with the same
service token.

Who calls it: a `sync_field_ids` run whose `SyncResult.reindex_needed` is
True, from a trigger that has no browser receipt (the background read, FI-3;
the cache refresh hook and the conversion scripts, FI-5). The config save doesn't: its own `upsert` receipt
already reaches the Agent. A pure conversion (names to IDs, same labels)
needs no re-index once FI-3 makes the snapshot report current names.

Best effort: never raises, and never blocks or fails the write that asked
for it. No actor is sent (`actor_email` None): the server, not a person,
made the change.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from app.config import get_settings
from app.helpers.http_client import get_http_client

logger = logging.getLogger(__name__)

# The knowledge proxy's own limit per job (`KnowledgeJobRequest`).
MAX_OPERATIONS_PER_JOB = 500


async def queue_component_reindex(component_ids: Iterable[int]) -> bool:
    """Ask the Agent to re-index these components (`upsert`). True when
    every job was accepted; False when nothing was asked for, the Agent is
    not configured (`AGENT_API_URL` / `AGENT_SYNC_TOKEN`), or a request
    failed (logged, without the token)."""
    ids: list[int] = []
    for component_id in component_ids:
        if isinstance(component_id, int) and not isinstance(component_id, bool) and component_id > 0:
            if component_id not in ids:
                ids.append(component_id)
    if not ids:
        return False
    settings = get_settings()
    base_url = (settings.AGENT_API_URL or "").strip().rstrip("/")
    token = (settings.AGENT_SYNC_TOKEN or "").strip()
    if not base_url or not token:
        logger.info("Agent re-index not queued (Agent not configured): components=%s", ids)
        return False
    ok = True
    for start in range(0, len(ids), MAX_OPERATIONS_PER_JOB):
        chunk = ids[start:start + MAX_OPERATIONS_PER_JOB]
        try:
            response = await get_http_client().post(
                f"{base_url}/page_content/jobs",
                headers={"X-Sync-Token": token},
                json={
                    "operations": [
                        {"component_id": component_id, "action": "upsert"}
                        for component_id in chunk
                    ],
                    "actor_email": None,
                    "session_id": None,
                },
            )
            response.raise_for_status()
        except Exception as exc:  # best effort: logged, never raised
            ok = False
            logger.warning(
                "Agent re-index request failed (components=%s): %s",
                chunk, type(exc).__name__,
            )
    return ok
