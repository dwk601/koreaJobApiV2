"""Meilisearch index settings for the `jobs` index.

Centralizing here means ``init-index`` (Task 4), ``reindex`` (Task 5), and
the query builder (Task 6) share one definition of which attributes are
searchable / sortable / filterable. Keep this file as the single source of
truth — if you add a filter, you must also add the attribute here.
"""
from __future__ import annotations

from datetime import datetime

from meilisearch_python_sdk import AsyncClient
from meilisearch_python_sdk.errors import MeilisearchApiError
from meilisearch_python_sdk.models.settings import MeilisearchSettings, TypoTolerance
from redis.asyncio import Redis

# Version both the per-document filter and the full rebuild checkpoint. Applying
# settings to an old index does not mark its documents or establish readiness.
DOCUMENT_VERSION = 3
VERSION_FILTER = f"sanitized_version = {DOCUMENT_VERSION}"
WATERMARK_KEY = f"sync:jobs:v{DOCUMENT_VERSION}:watermark"
READY_KEY = f"sync:jobs:v{DOCUMENT_VERSION}:ready"

# Order matters — Meilisearch weights matches higher up the list.
SEARCHABLE: list[str] = ["title", "company", "description"]

# Attributes we can sort by (epoch int for dates; numeric for salaries).
SORTABLE: list[str] = [
    "post_date_ts",
    "freshness_ts",
    "id",
    "salary_max",
    "salary_min",
    "company",
]

# Attributes we can filter by (and therefore request facet counts on).
FILTERABLE: list[str] = [
    "sanitized_version",
    "id",
    "source",
    "language",
    "job_category",
    "location_state",
    "location_city",
    "company_inferred",
    "salary_min",
    "salary_max",
    "salary_unit",
    "salary_currency",
    "post_date_ts",
    "freshness_ts",
]


TYPO_TOLERANCE = TypoTolerance(
    enabled=True,
    # Korean/English content has short tokens; keep defaults permissive.
    min_word_size_for_typos={"one_typo": 5, "two_typos": 9},
)


async def index_identity(client: AsyncClient, name: str) -> str | None:
    """Meili's creation timestamp follows the index through a swap, not its UID."""
    try:
        index = await client.get_index(name)
    except MeilisearchApiError as exc:
        if exc.code != "index_not_found":
            raise
        return None
    return f"{name}:{index.created_at.isoformat()}"


async def verified_watermark(redis: Redis, client: AsyncClient, name: str) -> datetime | None:
    """Reject stale Redis state after the live index is dropped or recreated."""
    raw, proof = await redis.mget(WATERMARK_KEY, READY_KEY)
    if not raw or not proof:
        return None
    try:
        watermark = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if watermark.tzinfo is None or proof != await index_identity(client, name):
        return None
    return watermark


def build_index_settings() -> MeilisearchSettings:
    """Return the canonical settings payload used by ``update_settings``."""
    return MeilisearchSettings(
        searchable_attributes=SEARCHABLE,
        sortable_attributes=SORTABLE,
        filterable_attributes=FILTERABLE,
        typo_tolerance=TYPO_TOLERANCE,
        stop_words=[],  # preserve short Korean tokens
        pagination={"maxTotalHits": 100_000},
    )
