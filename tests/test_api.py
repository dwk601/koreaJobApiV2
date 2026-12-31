from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.config import get_settings
from app.search.meili import get_meili_client
from app.sync.cli import _ensure_index_and_run as reindex
from app.sync.cli import _init_index
from tests.conftest import add_job

JOBS = "/api/v1/jobs"


async def test_legacy_detail(db, api):
    text = "Kitchen help wanted. " * 20 + "Mail secret@example.com"
    job_id = await add_job(
        db, "legacy-1", description=text, contact="secret@example.com",
        title="Cook secret@example.com", meta={"raw": "secret@example.com"},
    )
    for path in (f"{JOBS}/{job_id}", f"{JOBS}/record/legacy-1"):
        response = await api.get(path)
        assert response.status_code == 200, response.text
        job = response.json()
        assert "secret" not in response.text
        assert 0 < len(job["description"]) <= 280
        assert job["job_category"] == []
        assert job["location"] == {"raw": None, "city": None, "state": None}
        assert job["salary"]["parsed"] is False
        assert (job["language"], job["closed"]) == ("english", False)


async def test_undated_freshness(db, api):
    now = datetime.now(UTC)
    await add_job(db, "old", created_at=now - timedelta(days=100))
    await add_job(db, "new", created_at=now - timedelta(days=1))
    await reindex("full")
    since = (now - timedelta(days=60)).date().isoformat()
    response = await api.get(JOBS, params={"post_date_from": since})
    assert [job["record_id"] for job in response.json()["items"]] == ["new"]


async def test_full_replaces_orphans(db):
    job_id = await add_job(db, "kept")
    await _init_index()
    meili = get_meili_client()
    index = meili.index(get_settings().meili_index_name)
    task = await index.add_documents([{"id": job_id + 1, "title": "Orphan"}])
    await meili.wait_for_task(task.task_uid)
    await reindex("full")
    index = get_meili_client().index(get_settings().meili_index_name)
    assert [doc["id"] for doc in (await index.get_documents()).results] == [job_id]


async def test_incremental_closure(db, api):
    await db.execute("ALTER TABLE job_postings ADD closed BOOLEAN NOT NULL DEFAULT FALSE")
    job_id = await add_job(db, "closing")
    await add_job(db, "open")
    await reindex("full")
    assert (await api.get(f"{JOBS}/{job_id}")).json()["closed"] is False  # now cached
    await db.execute(
        "UPDATE job_postings SET closed = TRUE, updated_at = NOW() WHERE id = $1", job_id
    )
    await reindex("incremental")
    listing = (await api.get(JOBS)).json()
    assert [job["record_id"] for job in listing["items"]] == ["open"]
    assert (await api.get(f"{JOBS}/{job_id}")).json()["closed"] is True
    assert (await api.get(f"{JOBS}/stats")).json()["total_jobs"] == 1


async def test_redis_outage_fails_open(db, api, monkeypatch):
    job_id = await add_job(db, "outage")
    release = asyncio.Event()

    async def _silent(_reader, writer):  # accepts, never answers
        await release.wait()
        writer.close()

    server = await asyncio.start_server(_silent, "127.0.0.1", 0)
    monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0")
    get_settings.cache_clear()
    try:
        response = await asyncio.wait_for(api.get(f"{JOBS}/{job_id}"), 4)
        assert response.status_code == 200
    finally:
        release.set()
        server.close()
