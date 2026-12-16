"""Worker runs expose ``stopped_reason`` (string or null) to administrators only."""

from sqlalchemy import text

from app.routers import bot_management
from tests.test_external_resources_operations import client, database  # noqa: F401  (pytest fixtures)


def test_runs_and_run_detail_include_stopped_reason(database, client, monkeypatch):  # noqa: F811
    base = "/v2/external-resources/worker/runs"
    database.execute(text("""
        INSERT INTO external_worker_runs (id, status, mode, environment, stopped_reason) VALUES
            (71, 'completed', 'live', 'local', NULL),
            (72, 'failed', 'live', 'local', 'terminated'),
            (73, 'failed', 'live', 'local', 'drive_credentials_unavailable')
    """))
    database.commit()

    listed = client.get(base)
    assert listed.status_code == 200, listed.text
    assert [(run["id"], run["stopped_reason"]) for run in listed.json()["data"]] == [
        (73, "drive_credentials_unavailable"), (72, "terminated"), (71, None),
    ]
    # Existing fields are unchanged.
    assert {"id", "status", "mode", "selected", "outcomes", "progress", "message"} <= set(listed.json()["data"][0])

    detail = client.get(f"{base}/72")
    assert detail.status_code == 200, detail.text
    assert detail.json()["stopped_reason"] == "terminated"
    assert "config_snapshot" in detail.json()
    assert client.get(f"{base}/71").json()["stopped_reason"] is None

    monkeypatch.setattr(bot_management, "effective_pairs", lambda *_: set())
    assert client.get(base).status_code == 403
    assert client.get(f"{base}/72").status_code == 403
