from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta

import pytest

from app.cache.redis_client import get_redis
from app.config import get_settings
from app.search.meili import get_meili_client
from app.sync import runner
from app.sync.cli import _ensure_index_and_run as reindex
from app.sync.cli import _init_index
from tests.conftest import add_job, upgrade

JOBS = "/api/v1/jobs"


def pay(low: int, high: int, unit: str = "yearly") -> dict:
    return {"min": low, "max": high, "unit": unit, "currency": "USD", "parsed": True}


async def listed(api, **params) -> list[str]:
    response = await api.get(JOBS, params=params)
    assert response.status_code == 200, response.text
    return sorted(job["record_id"] for job in response.json()["items"])


async def walk(api, **params) -> list[str]:
    """Record ids of every page, following ``next_cursor``."""
    seen, cursor = [], {}
    for _ in range(10):
        page = (await api.get(JOBS, params={**params, **cursor})).json()
        seen += [job["record_id"] for job in page["items"]]
        if not page["next_cursor"]:
            return seen
        cursor = {"cursor": page["next_cursor"]}
    raise AssertionError(f"pagination never ended: {seen}")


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
    last_day = (now - timedelta(days=100)).date().isoformat()  # end date is inclusive
    response = await api.get(JOBS, params={"post_date_to": last_day})
    assert [job["record_id"] for job in response.json()["items"]] == ["old"]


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
    await upgrade(db)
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


async def test_upgraded_detail(db, api):
    await upgrade(db)
    meta = {"schema_version": "2", "source": "workingus", "source_job_id": "n1",
            "record_id": "up", "run_id": "r1", "section": "jobs",
            "list_url": "https://example.com/list", "detail_status": 200}
    job_id = await add_job(
        db, "up", excerpt="Stored excerpt", source_job_id="n1", likely_duplicate=True,
        meta={**meta, "raw_page": "private"},
    )
    job = (await api.get(f"{JOBS}/{job_id}")).json()
    assert job["description"] == job["excerpt"] == "Stored excerpt"
    assert (job["source_job_id"], job["likely_duplicate"]) == ("n1", True)
    assert job["meta"] == meta


async def test_missing_job_is_404(db, api):
    for path in (f"{JOBS}/99", f"{JOBS}/record/nope"):
        assert (await api.get(path)).status_code == 404


async def test_rate_limit_is_per_client(db, api, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_DEFAULT_PER_MIN", "2")
    get_settings.cache_clear()

    async def call(client: str):
        return await api.get(f"{JOBS}/stats", headers={"X-Forwarded-For": client})

    assert [(await call("192.0.2.1")).status_code for _ in range(2)] == [200, 200]
    blocked = await call("192.0.2.1")
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0
    assert (await call("192.0.2.2")).status_code == 200


async def test_newest_pages_cover_every_row(db, api):
    day = date(2026, 1, 10)
    midnight = datetime(2026, 1, 10, tzinfo=UTC)
    for number in (1, 2, 3):
        await add_job(db, f"dated-{number}", post_date=day)
        await add_job(db, f"undated-{number}", created_at=midnight, scraped_at=midnight)
    await add_job(db, "older", post_date=day - timedelta(days=1))
    await reindex("full")
    tied = [f"{kind}-{n}" for n in (3, 2, 1) for kind in ("undated", "dated")]
    assert await walk(api, sort="newest", limit=2) == [*tied, "older"]


async def test_chosen_sort_holds_across_pages(db, api):
    for record_id, company, low in (("a", "Alpha", 50), ("b", "Gamma", 90), ("c", "Beta", 30)):
        await add_job(db, record_id, company=company, salary=pay(low * 1000, low * 1000 + 9))
    await reindex("full")
    assert await walk(api, sort="salary_high", limit=1) == ["b", "a", "c"]
    assert await walk(api, sort="salary_low", limit=1) == ["c", "a", "b"]
    assert await walk(api, sort="company_az", limit=1) == ["a", "c", "b"]


async def test_filters_and_facets_agree(db, api):
    city = 'Fort "Hood"'
    base = {"source": "indeed", "job_category": ["food"], "salary": pay(50000, 70000),
            "location": {"city": city, "state": "TX"}}
    changes = {
        "match": {},
        "match-retail": {"job_category": ["retail"], "salary": pay(90000, 100000)},
        "other-source": {"source": "linkedin"},
        "other-city": {"location": {"city": "Austin", "state": "TX"}},
        "other-category": {"job_category": ["tech"]},
        "low-pay": {"salary": pay(20000, 30000)},
    }
    for record_id, change in changes.items():
        await add_job(db, record_id, **{**base, **change})
    await reindex("full")
    params = {"source": "indeed", "location_city": city, "salary_min": 40000,
              "job_category": ["food", "retail"]}
    assert await listed(api, **params) == ["match", "match-retail"]
    listing = (await api.get(JOBS, params=params)).json()
    counted = (await api.get(f"{JOBS}/facets", params=params)).json()
    assert listing["total_estimated"] == counted["total_estimated"] == 2
    assert listing["facets"] == counted["facets"] == {
        "source": {"indeed": 2},
        "language": {"english": 2},
        "job_category": {"food": 1, "retail": 1},
        "location_state": {"TX": 2},
        "salary_bucket": {"free": 0, "under_40k": 0, "40k_80k": 1, "80k_120k": 1,
                          "over_120k": 0},
    }


async def test_stats_cover_open_rows_only(db, api):
    await upgrade(db)
    await add_job(db, "a", job_category=["food"], salary=pay(40000, 60000))
    await add_job(db, "b", source="indeed", title="요리사", job_category=["food", "retail"],
                  salary=pay(80000, 100000))
    await add_job(db, "c", source="indeed", salary=pay(20, 25, "hourly"))
    await add_job(db, "d", source="linkedin", closed=True, job_category=["tech"],
                  salary=pay(200000, 200000))
    await db.execute("UPDATE job_postings SET job_category = 'null' WHERE record_id = 'c'")
    assert (await api.get(f"{JOBS}/stats")).json() == {
        "total_jobs": 3,
        "by_source": {"indeed": 2, "workingus": 1},
        "by_language": {"english": 2, "korean": 1},
        "by_category": {"food": 2, "retail": 1},
        "salary_stats": {"min_salary": 40000, "max_salary": 100000, "avg_salary": 70000,
                         "sample_size": 2},
    }


async def test_text_search(db, api):
    await add_job(db, "korean", title="요리사 모집")
    await add_job(db, "english", title="Warehouse Associate",
                  description="Forklift license preferred for this shift work.")
    await reindex("full")
    assert await listed(api, q="요리") == ["korean"]
    assert await listed(api, q="warehouse") == ["english"]
    assert await listed(api, q="forklift") == ["english"]


async def test_suggestions(db, api):
    await add_job(db, "a", title="요리사 모집", company="Seoul Kitchen")
    await add_job(db, "b", title="Server", company="Seoul Kitchen")
    await reindex("full")

    async def suggest(prefix: str) -> list[tuple[str, str]]:
        items = (await api.get(f"{JOBS}/suggest", params={"q": prefix})).json()["items"]
        return [(item["value"], item["type"]) for item in items if prefix in item["value"]]

    assert await suggest("Seoul") == [("Seoul Kitchen", "company")]
    assert await suggest("요리") == [("요리사 모집", "title")]


async def test_incremental_publishes_changes(db, api):
    edited = await add_job(db, "edited")
    await reindex("full")
    await db.execute(
        "UPDATE job_postings SET title = 'Baker', updated_at = NOW() WHERE id = $1", edited
    )
    await add_job(db, "new")
    # Committed late: its transaction time is already behind the watermark.
    await add_job(db, "late", updated_at=datetime.now(UTC) - timedelta(minutes=10))
    await reindex("incremental")
    items = (await api.get(JOBS)).json()["items"]
    assert {job["record_id"]: job["title"] for job in items} == {
        "edited": "Baker", "new": "Cook", "late": "Cook",
    }


async def test_failed_rebuild_keeps_index(db, api, monkeypatch):
    await add_job(db, "kept")
    await reindex("full")
    watermark = await get_redis().get(runner.WATERMARK_KEY)
    await add_job(db, "unindexable")
    build = runner.to_meili_doc
    monkeypatch.setattr(runner, "to_meili_doc", lambda job: {**build(job), "id": "bad id!"})
    with pytest.raises(Exception, match="."):
        await reindex("full")
    assert await listed(api) == ["kept"]
    assert await get_redis().get(runner.WATERMARK_KEY) == watermark


async def test_full_waits_for_lock(db):
    await add_job(db, "a")
    await get_redis().set(runner.LOCK_KEY, "incremental", ex=1)
    assert await reindex("full") == {"pushed": 1, "skipped": 0}


async def test_alembic_upgrade_leaves_etl_schema(db):
    await upgrade(db)
    await add_job(db, "a")
    shape = ("SELECT table_name, column_name FROM information_schema.columns "
             "WHERE table_schema = 'public' AND table_name <> 'alembic_version' ORDER BY 1, 2")
    before = await db.fetch(shape)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    assert await db.fetch(shape) == before
    assert await db.fetchval("SELECT count(*) FROM job_postings") == 1
