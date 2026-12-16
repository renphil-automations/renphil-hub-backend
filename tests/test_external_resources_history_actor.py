"""The per-resource history exposes ``actor_email`` to administrators only."""

from sqlalchemy import text

from app.routers import bot_management
from tests.test_external_resources_operations import client, database  # noqa: F401  (pytest fixtures)


def test_history_events_include_actor_email_for_admins_only(database, client, monkeypatch):  # noqa: F811
    base = "/v2/external-resources"
    database.execute(text("""
        INSERT INTO content_links (id, url, provider, resource_type) VALUES (1, 'https://example.test/a.pdf', 'Web', 'PDF')
    """))
    database.execute(text("""
        INSERT INTO content_link_events (link_id, source, action, outcome, environment)
        VALUES (1, 'worker', 'inspection', 'ingested', 'local')
    """))
    database.execute(text("INSERT INTO components (id, title, link) VALUES (8, 'Linked component', 'component-8')"))
    database.execute(text("INSERT INTO component_link_map (link_id) VALUES (1)"))
    database.commit()
    updated_at = client.get(base + "/resources/1").json()["updated_at"]
    decision = client.put(base + "/resources/1/ingestion-decision",
                          json={"ingestion_enabled": True, "expected_updated_at": updated_at})
    assert decision.status_code == 200, decision.text

    result = client.get(base + "/resources/1/history")
    assert result.status_code == 200, result.text
    events = result.json()["data"]
    assert [(event["source"], event["action"], event["actor_email"]) for event in events] == [
        ("admin", "ingestion_enabled", "admin@example.test"),
        ("worker", "inspection", None),
    ]
    # Existing fields are unchanged.
    assert {"id", "created_at", "source", "action", "outcome", "failure_code", "duration_ms", "worker_run_id"} <= set(events[0])

    monkeypatch.setattr(bot_management, "effective_pairs", lambda *_: set())
    assert client.get(base + "/resources/1/history").status_code == 403
