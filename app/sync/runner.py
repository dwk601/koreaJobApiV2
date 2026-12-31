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
from meilisearch_python_sdk.models.task import TaskInfo
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.cache.keys import GENERATION_KEY
from app.config import Settings, get_settings
from app.db.models import JobPosting
from app.logging import get_logger
from app.records import normalize
from app.repositories import job_postings_pg as repo
from app.search.index_config import (
    READY_KEY,
    WATERMARK_KEY,
    build_index_settings,
    index_identity,
    verified_watermark,
)
from app.search.meili import with_retries
from app.sync.document import to_meili_doc

LOCK_KEY = "sync:jobs:lock"
_EPOCH = datetime.fromtimestamp(0, tz=UTC)
_RELEASE = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_RENEW = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)

# Only a verified full swap supplies a new readiness proof. A delta can move
# the watermark but cannot make an unverified index searchable.
_CHECKPOINT = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[3] == '1' then redis.call('incr', KEYS[2]) end
redis.call('set', KEYS[3], ARGV[2])
if ARGV[4] ~= '' then redis.call('set', KEYS[4], ARGV[4]) end
return 1
"""

logger = get_logger(__name__)


class Lease:
    """Ownership of the sync lock."""

    def __init__(self, redis: Redis, token: str, ttl: int) -> None:
        self.redis, self.token, self.ttl = redis, token, ttl

    async def ensure(self) -> None:
        """Renew the lock, or raise: a stale owner must not publish anything."""
        if not await self.redis.eval(_RENEW, 1, LOCK_KEY, self.token, self.ttl):
            raise RuntimeError("sync lock lost; stopping before publishing")

    async def checkpoint(self, watermark: datetime, *, changed: bool, proof: str = "") -> None:
        saved = await self.redis.eval(
            _CHECKPOINT, 4, LOCK_KEY, GENERATION_KEY, WATERMARK_KEY, READY_KEY,
            self.token, watermark.isoformat(), int(changed), proof,
        )
        if not saved:
            raise RuntimeError("sync lock lost; checkpoint not saved")


@contextlib.asynccontextmanager
async def sync_lock(redis: Redis, ttl: int, wait: float = 0) -> AsyncIterator[Lease | None]:
    """Yield a lease while holding the lock, or None if still busy after ``wait`` s."""
    token = uuid4().hex
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    held = bool(await redis.set(LOCK_KEY, token, nx=True, ex=ttl))
    while not held and loop.time() < deadline:
        await asyncio.sleep(1)
        held = bool(await redis.set(LOCK_KEY, token, nx=True, ex=ttl))
    try:
        yield Lease(redis, token, ttl) if held else None
    finally:
        if held:
            await redis.eval(_RELEASE, 1, LOCK_KEY, token)


async def _done(client: AsyncClient, task: TaskInfo) -> None:
    """Wait for a Meili task and raise if it failed."""
    await client.wait_for_task(task.task_uid, timeout_in_ms=120_000, raise_for_status=True)


async def _upsert(client: AsyncClient, index_name: str, docs: list[dict], lease: Lease) -> None:
    async def _op() -> None:
        await lease.ensure()
        task = await client.index(index_name).add_documents(docs, primary_key="id")
        await _done(client, task)

    await with_retries(f"meili.add_documents({len(docs)} docs)", _op)


async def _index_exists(client: AsyncClient, index_name: str) -> bool:
    return await index_identity(client, index_name) is not None


async def _rebuild(
    session: AsyncSession, meili: AsyncClient, settings: Settings, lease: Lease
) -> dict[str, int]:
    live = settings.meili_index_name
    building = f"{live}_build_{uuid4().hex}"
    # Read before the rows: anything committed later is replayed by incremental.
    watermark = await repo.max_updated_at(session) or _EPOCH
    stmt = (await repo.select_postings(session)).order_by(JobPosting.id)
    total = 0
    await lease.ensure()
    try:
        index = await meili.create_index(building, primary_key="id", wait=True)
        proof = f"{live}:{index.created_at.isoformat()}"
        await lease.ensure()
        await _done(meili, await index.update_settings(build_index_settings()))

        result = await session.stream(stmt.execution_options(yield_per=settings.sync_batch_size))
        async for rows in result.mappings().partitions(settings.sync_batch_size):
            docs = [to_meili_doc(job) for job in map(normalize, rows) if not job["closed"]]
            if docs:
                await _upsert(meili, building, docs, lease)
                total += len(docs)

        indexed = (await meili.index(building).get_stats()).number_of_documents
        if indexed != total:
            raise RuntimeError(f"rebuild count mismatch: expected {total}, indexed {indexed}")

        if not await _index_exists(meili, live):
            await lease.ensure()
            await meili.create_index(live, primary_key="id", wait=True)
        await lease.ensure()
        await _done(meili, await meili.swap_indexes([(live, building)]))
        if await index_identity(meili, live) != proof:
            raise RuntimeError("rebuild swap did not publish the verified index")
        await lease.checkpoint(watermark, changed=True, proof=proof)
    finally:
        # After the swap this name holds the old documents; after a failure,
        # the partial build. Either way only our own index is removed.
        try:
            await meili.delete_index_if_exists(building)
        except Exception as exc:  # noqa: BLE001 - must not mask the real error
            logger.warning("sync.cleanup.failed", index=building, error=type(exc).__name__)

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
    async with sync_lock(redis, settings.sync_lock_ttl, wait=settings.sync_lock_ttl) as lease:
        if not lease:
            raise RuntimeError("full reindex could not obtain the sync lock")
        return await _rebuild(session, meili, settings, lease)


async def incremental_reindex(
    session: AsyncSession,
    meili: AsyncClient,
    redis: Redis,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Apply rows changed since the watermark, replaying an overlap window."""
    settings = settings or get_settings()

    async with sync_lock(redis, settings.sync_lock_ttl) as lease:
        if not lease:
            logger.warning("sync.incremental.lock_held")
            return {"pushed": 0, "skipped": 1}

        watermark = await verified_watermark(redis, meili, settings.meili_index_name)
        # A delta on an unverified index would publish only recent rows.
        if watermark is None:
            return await _rebuild(session, meili, settings, lease)
        logger.info("sync.incremental.start", watermark=watermark.isoformat())

        # updated_at is a transaction timestamp, so a commit can land behind
        # the watermark. Re-reading a window is safe: both writes are idempotent.
        # Correctness depends on the ETL bounding every load transaction to
        # under 30 minutes, well inside SYNC_OVERLAP_SECONDS (default 3600).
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
                await _upsert(meili, settings.meili_index_name, docs, lease)
            if closed:
                index = meili.index(settings.meili_index_name)
                await lease.ensure()
                await _done(meili, await index.delete_documents(closed))
            pushed += len(docs)
            deleted += len(closed)
            newest = max(newest, *(job["updated_at"] for job in jobs))

        await lease.checkpoint(newest, changed=bool(pushed or deleted))
        logger.info("sync.incremental.done", pushed=pushed, deleted=deleted)
        return {"pushed": pushed, "deleted": deleted, "skipped": 0}
