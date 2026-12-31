"""Disposable Postgres, Redis and Meilisearch on random loopback ports."""
from __future__ import annotations

import json
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import httpx
import pytest
import redis

from app.cache.redis_client import close_redis
from app.config import get_settings
from app.db.engine import close_engine
from app.main import create_app
from app.search.meili import close_meili, get_meili_client

SCHEMA = (Path(__file__).parent / "fixtures" / "etl_schema.sql").read_text(encoding="utf-8")
SERVICES = {  # image, port, tmpfs data dir, environment
    "pg": ("postgres:17-alpine", 5432, "/var/lib/postgresql/data", ["POSTGRES_PASSWORD=t"]),
    "redis": ("redis:7-alpine", 6379, "/data", []),
    "meili": ("getmeili/meilisearch:v1.10", 7700, "/meili_data",
              ["MEILI_MASTER_KEY=testMasterKey", "MEILI_NO_ANALYTICS=true"]),
}


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture(scope="session")
def services():
    names, ports = [], {}
    try:
        for key, (image, port, data, env) in SERVICES.items():
            names.append(f"koreer-api-test-{key}-{uuid.uuid4().hex[:8]}")
            _docker("run", "-d", "--rm", "--name", names[-1], "--tmpfs", data,
                    "-p", f"127.0.0.1::{port}", *[a for e in env for a in ("-e", e)], image)
            ports[key] = _docker("port", names[-1], f"{port}/tcp").split()[0].rsplit(":")[-1]
        yield {
            "DATABASE_URL": f"postgresql+asyncpg://postgres:t@127.0.0.1:{ports['pg']}/postgres",
            "REDIS_URL": f"redis://127.0.0.1:{ports['redis']}/0",
            "MEILI_URL": f"http://127.0.0.1:{ports['meili']}",
            "MEILI_MASTER_KEY": "testMasterKey",
        }
    finally:
        for name in names:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


async def _until_ready(probe) -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            return await probe()
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.2)


@pytest.fixture
async def db(services, monkeypatch):
    """A fresh legacy-schema database and an asyncpg connection to it."""
    for key, value in services.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    dsn = services["DATABASE_URL"].replace("+asyncpg", "")

    async def _meili() -> None:
        httpx.get(f"{services['MEILI_URL']}/health").raise_for_status()

    async def _redis() -> None:
        redis.from_url(services["REDIS_URL"]).flushdb()

    await _until_ready(_meili)
    await _until_ready(_redis)
    await get_meili_client().delete_index_if_exists(get_settings().meili_index_name)
    conn = await _until_ready(lambda: asyncpg.connect(dsn))
    await conn.execute("DROP TABLE IF EXISTS job_postings; " + SCHEMA)
    try:
        yield conn
    finally:
        await conn.close()
        await close_meili()
        await close_redis()
        await close_engine()
        get_settings.cache_clear()


async def add_job(conn, record_id: str, **fields) -> int:
    row = {"record_id": record_id, "source": "workingus", "title": "Cook",
           "scraped_at": datetime.now(UTC), **fields}
    for key in ("location", "salary", "job_category", "meta"):
        if key in row:
            row[key] = json.dumps(row[key])
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    return await conn.fetchval(
        f"INSERT INTO job_postings ({', '.join(row)}) VALUES ({marks}) RETURNING id",
        *row.values(),
    )


@pytest.fixture
async def api():
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def upgrade(conn) -> None:
    """Add the ETL contract's columns to the legacy table."""
    for ddl in (
        "source_job_id TEXT", "first_seen TIMESTAMPTZ", "last_seen TIMESTAMPTZ",
        "closed BOOLEAN NOT NULL DEFAULT FALSE", "last_missed_run_id UUID",
        "likely_duplicate BOOLEAN NOT NULL DEFAULT FALSE", "excerpt VARCHAR(280)",
    ):
        await conn.execute(f"ALTER TABLE job_postings ADD {ddl}")
