"""Sync orchestration (full + incremental reindex).

Full rebuilds into a temporary index and swaps it in only after every task and
the document count check out; incremental upserts open changes and deletes
closed ones. A Redis lock (owned token) prevents overlapping runs, and the
watermark / cache generation move only after Meilisearch accepted everything.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from meilisearch_python_sdk import AsyncClient
from meilisearch_python_sdk.errors import MeilisearchApiError
from meilisearch_python_sdk.models.task import TaskInfo
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.cache.keys import GENERATION_KEY
from app.config import Settings, get_settings
from app.db.models import JobPosting
from app.logging import get_logger
from app.records import normalize
from app.repositories import job_postings_pg as repo
from app.search.index_config import build_index_settings
from app.search.meili import with_retries
from app.sync.document import to_meili_doc

LOCK_KEY = "sync:jobs:lock"
# Versioned: a missing watermark forces a full rebuild, which replaces any
# index written by an older release.
WATERMARK_KEY = "sync:jobs:v2:watermark"
_EPOCH = datetime.fromtimestamp(0, tz=UTC)
_RELEASE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)

logger = get_logger(__name__)


@contextlib.asynccontextmanager
async def sync_lock(redis: Redis, ttl: int, wait: float = 0) -> AsyncIterator[bool]:
    """Yield True while holding the lock, or False if still busy after ``wait`` s."""
    token = uuid4().hex
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    held = bool(await redis.set(LOCK_KEY, token, nx=True, ex=ttl))
    while not held and loop.time() < deadline:
        await asyncio.sleep(2)
        held = bool(await redis.set(LOCK_KEY, token, nx=True, ex=ttl))
    try:
        yield held
    finally:
        if held:
            await redis.eval(_RELEASE, 1, LOCK_KEY, token)


async def get_watermark(redis: Redis) -> datetime | None:
    raw = await redis.get(WATERMARK_KEY)
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


async def _done(client: AsyncClient, task: TaskInfo) -> None:
    """Wait for a Meili task and raise if it failed."""
    await client.wait_for_task(task.task_uid, timeout_in_ms=120_000, raise_for_status=True)


async def _upsert(client: AsyncClient, index_name: str, docs: list[dict]) -> None:
    async def _op() -> None:
        task = await client.index(index_name).add_documents(docs, primary_key="id")
        await _done(client, task)

    await with_retries(f"meili.add_documents({len(docs)} docs)", _op)


async def _rebuild(
    session: AsyncSession, meili: AsyncClient, redis: Redis, settings: Settings
) -> dict[str, int]:
    live = settings.meili_index_name
    building = f"{live}_build_{uuid4().hex}"
    # Read before the rows: anything committed later is replayed by incremental.
    watermark = await repo.max_updated_at(session) or _EPOCH
    stmt = (await repo.select_postings(session)).order_by(JobPosting.id)
    total = 0
    try:
        await meili.create_index(building, primary_key="id", wait=True)
        await _done(meili, await meili.index(building).update_settings(build_index_settings()))

        result = await session.stream(stmt.execution_options(yield_per=settings.sync_batch_size))
        async for rows in result.mappings().partitions(settings.sync_batch_size):
            docs = [to_meili_doc(job) for job in map(normalize, rows) if not job["closed"]]
            if docs:
                await _upsert(meili, building, docs)
                total += len(docs)

        indexed = (await meili.index(building).get_stats()).number_of_documents
        if indexed != total:
            raise RuntimeError(f"rebuild count mismatch: expected {total}, indexed {indexed}")

        try:
            await meili.get_index(live)
        except MeilisearchApiError as exc:
            if exc.code != "index_not_found":
                raise
            await meili.create_index(live, primary_key="id", wait=True)
        await _done(meili, await meili.swap_indexes([(live, building)]))
    finally:
        # After the swap this name holds the old documents; after a failure,
        # the partial build. Either way only our own index is removed.
        try:
            await meili.delete_index_if_exists(building)
        except Exception as exc:  # noqa: BLE001 - must not mask the real error
            logger.warning("sync.cleanup.failed", index=building, error=type(exc).__name__)

    await redis.incr(GENERATION_KEY)
    await redis.set(WATERMARK_KEY, watermark.isoformat())
    logger.info("sync.full.done", pushed=total)
    return {"pushed": total, "skipped": 0}


async def full_reindex(
    session: AsyncSession,
    meili: AsyncClient,
    redis: Redis,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Replace the index with the open rows. Waits for a running sync to finish."""
    settings = settings or get_settings()
    async with sync_lock(redis, settings.sync_lock_ttl, wait=settings.sync_lock_ttl) as held:
        if not held:
            raise RuntimeError("full reindex could not obtain the sync lock")
        return await _rebuild(session, meili, redis, settings)


async def incremental_reindex(
    session: AsyncSession,
    meili: AsyncClient,
    redis: Redis,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Apply rows changed since the watermark, replaying an overlap window."""
    settings = settings or get_settings()

    async with sync_lock(redis, settings.sync_lock_ttl) as held:
        if not held:
            logger.warning("sync.incremental.lock_held")
            return {"pushed": 0, "skipped": 1}

        watermark = await get_watermark(redis)
        if watermark is None:
            return await _rebuild(session, meili, redis, settings)
        logger.info("sync.incremental.start", watermark=watermark.isoformat())

        # updated_at is a transaction timestamp, so a commit can land behind
        # the watermark. Re-reading a window is safe: both writes are idempotent.
        since = watermark - timedelta(seconds=settings.sync_overlap_seconds)
        stmt = (
            (await repo.select_postings(session))
            .where(JobPosting.updated_at >= since)
            .order_by(JobPosting.updated_at, JobPosting.id)
        )
        result = await session.stream(stmt.execution_options(yield_per=settings.sync_batch_size))
        pushed = deleted = 0
        newest = watermark
        async for rows in result.mappings().partitions(settings.sync_batch_size):
            jobs = [normalize(row) for row in rows]
            docs = [to_meili_doc(job) for job in jobs if not job["closed"]]
            closed = [str(job["id"]) for job in jobs if job["closed"]]
            if docs:
                await _upsert(meili, settings.meili_index_name, docs)
            if closed:
                index = meili.index(settings.meili_index_name)
                await _done(meili, await index.delete_documents(closed))
            pushed += len(docs)
            deleted += len(closed)
            newest = max(newest, *(job["updated_at"] for job in jobs))

        if pushed or deleted:
            await redis.incr(GENERATION_KEY)
        await redis.set(WATERMARK_KEY, newest.isoformat())
        logger.info("sync.incremental.done", pushed=pushed, deleted=deleted)
        return {"pushed": pushed, "deleted": deleted, "skipped": 0}
