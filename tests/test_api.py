from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from meilisearch_python_sdk import AsyncClient
from meilisearch_python_sdk.errors import MeilisearchTaskFailedError
from meilisearch_python_sdk.index import AsyncIndex

from app.cache.redis_client import get_redis
from app.config import get_settings
from app.logging import configure_logging
from app.search.meili import get_meili_client
from app.sync import runner
from app.sync.cli import _ensure_index_and_run as reindex
from app.sync.cli import _init_index
from tests.conftest import add_job, upgrade

JOBS = "/api/v1/jobs"
CHECKPOINT = (runner.GENERATION_KEY, runner.WATERMARK_KEY, runner.READY_KEY)
# Every way of writing an address that the shared ETL/API rule must remove.
EMAILS = (
    *(f"sentinel@exam{gap}ple.com" for gap in ("<br>", "<br/>", "<br />", " ", "\n")),
    "sentinel@sentinelmail.com",
    "sentinel @ sentinelmail . com",
    "<b>sentinel</b>@sentinelmail.com",
    "sen<b>tinel</b>@sentinelmail.com",
    "sen\u200btinel@sentinelmail.com",
    "sentinel%40sentinelmail.com",
    "sentinel%2540sentinelmail.com",
    "sentinel&#64;sentinelmail&#46;com",
    "sentinel@sentinelmail. com",
    "sentinel@sentinelmail,com",
    "sentinel, @, sentinelmail.com",
    "sentinel(at)sentinelmail.dev",
    "sentinel [at] sentinelmail [dot] ai",
    "sentinel at sentinelmail dot com",
    "sentinel 골뱅이 sentinelmail.com",
    "sentinel골뱅이sentinelmail",
    "사용자@회사.한국", "user@domain.컴", "name [@] domain.com", "name at domain.ai",
    "name 골뱅이 domain 닷컴", "name골뱅이domain.com", "name 골뱅이 domain 점 com",
    "name@domain닷컴", "name<at>domain.com",
)
BENIGN = ["Cook @ Kim. Now", "Cashier@Duluth, GA", "Open @ 9, apply"]
LEAK = "sentinel"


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
    text = "Mail secret@example.com now. " + "Kitchen help wanted. " * 20
    job_id = await add_job(
        db, "legacy-1", description=text, contact="secret@example.com",
        title="Cook secret@example.com " + "long " * 100, meta={"raw": "secret@example.com"},
        job_category=[*EMAILS, *BENIGN],
        link="https://user:pw@example.com/p?token=abc&wr_id=5",
    )
    for path in (f"{JOBS}/{job_id}", f"{JOBS}/record/legacy-1"):
        response = await api.get(path)
        assert response.status_code == 200, response.text
        job = response.json()
        assert "secret" not in response.text
        assert job["job_category"] == BENIGN
        assert 0 < len(job["description"]) <= 280
        assert len(job["title"]) <= 280
        assert job["link"] == "https://example.com/p?wr_id=5"
        assert job["location"] == {"raw": None, "city": None, "state": None}
        assert job["salary"]["parsed"] is False
        assert (job["language"], job["closed"]) == ("english", False)

    short = "Call the front desk today"
    await add_job(db, "legacy-2", title=None, language="unknown", description=short)
    job = (await api.get(f"{JOBS}/record/legacy-2")).json()
    assert job["description"] != short
    assert (job["title"], job["language"]) == ("Untitled listing", "english")
    assert (await api.get(f"{JOBS}/stats")).json()["by_category"] == dict.fromkeys(BENIGN, 1)
    await reindex("full")
    listing = await api.get(JOBS)
    assert listing.status_code == 200 and LEAK not in listing.text
    facets = (await api.get(f"{JOBS}/facets")).json()["facets"]
    assert facets["job_category"] == dict.fromkeys(BENIGN, 1)


async def test_debug_logs_hold_no_rows(db, api, capsys):
    await upgrade(db)
    body = "Public excerpt with a private tail: sentinel text hidden."
    await add_job(db, "a", description=body, excerpt=body, job_category=list(EMAILS),
                  meta={"section": "Day<br>shift sentinel@exam ple.com"},
                  company="sentinel<at>example.com", contact="sentinel@example.com")
    configure_logging("DEBUG")
    try:
        for _ in range(2):  # cold and warm detail
            response = await api.get(f"{JOBS}/record/a")
            assert response.status_code == 200 and LEAK not in response.text
            job = response.json()
            assert job["meta"] == {"section": "Day shift"}
            assert job["description"] == job["excerpt"] != body
        await reindex("full")
        docs = await get_meili_client().index(get_settings().meili_index_name).get_documents()
        keys = [key async for key in get_redis().scan_iter("*:job:*")]
        assert keys and LEAK not in str((keys, await get_redis().mget(keys), docs.results))
        assert LEAK not in capsys.readouterr().out
    finally:
        configure_logging("INFO")


async def test_old_index_and_cache_are_sanitized(db, api, monkeypatch):
    job_id = await add_job(db, "a")
    dirty = "sentinel@sentinelmail.com"
    paths = (JOBS, f"{JOBS}?q=onlyoldtoken", f"{JOBS}/facets", f"{JOBS}/suggest?q=Cook")

    async def seed_legacy():
        meili = get_meili_client()
        index = meili.index(get_settings().meili_index_name)
        old = {"id": job_id, "record_id": "a", "source": "indeed", "title": f"Cook {dirty}",
               "company": dirty, "location_city": dirty, "location_state": dirty,
               "salary_unit": dirty, "job_category": [dirty], "freshness_ts": 0,
               "description": "onlyoldtoken"}
        await meili.wait_for_task((await index.add_documents([old])).task_uid)

    async def blocked():
        for path in paths:
            response = await api.get(path)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE"

    await _init_index()
    await get_redis().set("sync:jobs:v3:watermark", datetime.now(UTC).isoformat())
    await seed_legacy()
    await blocked()
    with monkeypatch.context() as patch:
        patch.setattr(AsyncClient, "swap_indexes", AsyncMock(side_effect=RuntimeError("swap")))
        with pytest.raises(RuntimeError, match="swap"):
            await reindex("full")
    assert await get_redis().mget(CHECKPOINT) == [None, None, None]
    await blocked()
    await reindex("full")
    await seed_legacy()  # even an unmarked row on a verified index cannot match
    for path in paths:
        response = await api.get(path)
        assert response.status_code == 200 and LEAK not in response.text
        body = response.json()
        assert not body.get("items") and not body.get("total_estimated")
        if "facets" in body:
            assert not any(body["facets"]["salary_bucket"].values())
    await get_meili_client().delete_index_if_exists(get_settings().meili_index_name)
    await _init_index()
    await blocked()  # cached responses and Redis proof refer to the replaced index

    await api.get(f"{JOBS}/{job_id}")
    [key] = [key async for key in get_redis().scan_iter("*:job:id:*")]
    assert not key.startswith("v3:")
    cached = json.loads(await get_redis().get(key))
    cached.update(company=dirty, contact=dirty, job_category=[dirty], description="sentinel body")
    await get_redis().set(key, json.dumps(cached))
    response = await api.get(f"{JOBS}/{job_id}")
    assert response.status_code == 200 and LEAK not in response.text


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
    assert await listed(api, post_date_to="9999-12-31") == ["new", "old"]


async def test_full_replaces_orphans(db):
    await upgrade(db)
    job_id = await add_job(db, "kept")
    await add_job(db, "closed", closed=True)
    await _init_index()
    meili = get_meili_client()
    index = meili.index(get_settings().meili_index_name)
    task = await index.add_documents([{"id": job_id + 100, "title": "Orphan"}])
    await meili.wait_for_task(task.task_uid)
    await reindex("full")
    index = get_meili_client().index(get_settings().meili_index_name)
    assert [doc["id"] for doc in (await index.get_documents()).results] == [job_id]


async def test_incremental_closure(db, api):
    await upgrade(db)
    job_id = await add_job(db, "closing")
    await add_job(db, "open")
    await reindex("full")
    paths = (f"{JOBS}/{job_id}", f"{JOBS}/record/closing")
    for path in paths:
        assert (await api.get(path)).json()["closed"] is False  # now cached
    await db.execute(
        "UPDATE job_postings SET closed = TRUE, updated_at = NOW() WHERE id = $1", job_id
    )
    await reindex("incremental")
    listing = (await api.get(JOBS)).json()
    assert [job["record_id"] for job in listing["items"]] == ["open"]
    for path in paths:
        assert (await api.get(path)).json()["closed"] is True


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
    native = "4403312040"  # looks like a phone number; identifiers are not redacted
    meta = {"schema_version": "2", "source": "linkedin", "source_job_id": native,
            "record_id": "up", "run_id": "r1", "section": "jobs",
            "list_url": "https://example.com/list", "detail_status": 200}
    job_id = await add_job(
        db, "up", excerpt="Stored excerpt", source_job_id=native, likely_duplicate=True,
        meta={**meta, "raw_page": "private"},
    )
    job = (await api.get(f"{JOBS}/{job_id}")).json()
    assert job["description"] == job["excerpt"] == "Stored excerpt"
    assert (job["source_job_id"], job["likely_duplicate"]) == (native, True)
    assert job["meta"] == meta

    bad = await add_job(
        db, "name골뱅이domain.com", source="user@domain.컴", source_job_id="me@example.com",
        link="https://example.com/name%2540domain.com",
        description="Whole<br>body", excerpt="Whole body",
        meta={"detail_status": "page text", "run_id": "two words", "section": "사용자@회사.한국",
              "record_id": "name골뱅이domain.com", "list_url": "https://ex.org/?k=a%2540b.com"},
    )
    job = (await api.get(f"{JOBS}/{bad}")).json()
    assert job["excerpt"] != "Whole body"
    assert (job["record_id"], job["source"]) == ("", "")
    assert (job["source_job_id"], job["meta"], job["link"]) == (None, None, None)


async def test_missing_job_is_404(db, api):
    for path in (f"{JOBS}/99", f"{JOBS}/record/nope"):
        assert (await api.get(path)).status_code == 404

    # Capture the server separately: ASGITransport misses Uvicorn's access log.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}{JOBS}/record"
        fd = sock.fileno()
        cmd = [sys.executable, "-B", "-m", "uvicorn", "app.main:app", "--fd", str(fd)]
        with subprocess.Popen(cmd, pass_fds=(fd,), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as server:
            try:
                for at in ("@", "%40"):
                    response = httpx.get(f"{url}/sentinel{at}example.com", timeout=10,
                                         headers={"X-Request-ID": "record-test"})
                    assert response.status_code == 404
                    assert response.headers["X-Request-ID"] == "record-test"
            finally:
                server.terminate()
                output, _ = server.communicate(timeout=10)
    assert LEAK not in output
    events = [json.loads(line) for line in output.splitlines() if '"request.' in line]
    assert [(e["event"], e.get("status")) for e in events] == [
        ("request.start", None), ("request.end", 404),
    ] * 2
    for event in events:
        assert event["request_id"] == "record-test"
        assert event["path"] == JOBS + "/record/{record_id}"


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
    await add_job(db, "a", job_category=["food name at domain.ai"], salary=pay(40000, 60000))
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
    checkpoint = await get_redis().mget(CHECKPOINT)
    await add_job(db, "another")
    build = runner.to_meili_doc

    async def rejected(failure, match: str | None) -> None:
        with pytest.raises(failure, match=match):
            await reindex("full")
        assert await listed(api) == ["kept"]
        assert await get_redis().mget(CHECKPOINT) == checkpoint

    with monkeypatch.context() as patch:  # Meili rejects the documents
        patch.setattr(runner, "to_meili_doc", lambda job: {**build(job), "id": "bad id!"})
        await rejected(MeilisearchTaskFailedError, None)
    with monkeypatch.context() as patch:  # every task succeeds but a row is lost
        patch.setattr(runner, "to_meili_doc", lambda job: {**build(job), "id": 1})
        await rejected(RuntimeError, "count mismatch")

    async def failing(index, _settings):
        return await index.add_documents([{"id": "bad id!"}])

    monkeypatch.setattr(AsyncIndex, "update_settings", failing)
    for command in (_init_index, lambda: reindex("full")):  # settings task fails
        with pytest.raises(MeilisearchTaskFailedError):
            await command()


async def test_lost_lock_publishes_nothing(db, api, monkeypatch):
    await upgrade(db)
    await add_job(db, "kept")
    upsert, swap = runner._upsert, AsyncClient.swap_indexes
    lease_left = []

    async def slow_upsert(*args):
        await upsert(*args)
        await get_redis().expire(runner.LOCK_KEY, 5)  # most of the lease used up

    async def recording_swap(client, indexes):
        lease_left.append(await get_redis().ttl(runner.LOCK_KEY))
        return await swap(client, indexes)

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_upsert", slow_upsert)
        patch.setattr(AsyncClient, "swap_indexes", recording_swap)
        await reindex("full")
    assert lease_left[0] > 5  # renewed while working
    checkpoint = await get_redis().mget(CHECKPOINT)
    await add_job(db, "during-full", updated_at=datetime.now(UTC) + timedelta(minutes=1))

    async def interrupted(operation, hook):
        original = getattr(runner, hook)

        async def stolen(*args):
            result = await original(*args)
            await get_redis().set(runner.LOCK_KEY, "new-owner")
            return result

        await get_redis().delete(runner.LOCK_KEY)
        with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="lock lost"):
            patch.setattr(runner, hook, stolen)
            await reindex(operation)
        assert await get_redis().mget(CHECKPOINT) == checkpoint
        assert await get_redis().get(runner.LOCK_KEY) == "new-owner"

    await interrupted("full", "_upsert")
    await interrupted("full", "_index_exists")
    assert await listed(api, limit=10) == ["kept"]
    await db.execute("UPDATE job_postings SET closed = TRUE WHERE record_id = 'kept'")
    await interrupted("incremental", "_upsert")
    assert "kept" in await listed(api)  # loss during upsert must prevent the delete


async def test_missing_index_forces_rebuild(db, api):
    await add_job(db, "older", updated_at=datetime.now(UTC) - timedelta(days=2))
    await add_job(db, "newer")
    await reindex("full")
    await get_meili_client().delete_index_if_exists(get_settings().meili_index_name)
    await reindex("incremental")
    assert await listed(api) == ["newer", "older"]


async def test_full_waits_for_lock(db):
    await add_job(db, "a")
    await get_redis().set(runner.LOCK_KEY, "incremental")
    full = asyncio.create_task(reindex("full"))
    done, _ = await asyncio.wait([full], timeout=1.5)
    assert not done, "full did not wait for the lock"
    await get_redis().delete(runner.LOCK_KEY)
    assert await asyncio.wait_for(full, 10) == {"pushed": 1, "skipped": 0}


async def test_alembic_upgrade_leaves_etl_schema(db):
    await upgrade(db)
    await add_job(db, "a")
    shape = ("SELECT table_name, column_name FROM information_schema.columns "
             "WHERE table_schema = 'public' AND table_name <> 'alembic_version' ORDER BY 1, 2")
    before = await db.fetch(shape)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)
    assert await db.fetch(shape) == before
    assert await db.fetchval("SELECT count(*) FROM job_postings") == 1
