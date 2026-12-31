"""Postgres read-only repository for `job_postings`.

This module is the single place that knows SQL for:
  * single-row lookups (by numeric id or record_id),
  * the projection sync reads, and
  * whole-table aggregates powering /stats.

The ETL owns the schema and may not have migrated it yet, so the lifecycle
columns are selected only when they exist.

Search/filter/facet queries do NOT go through Postgres — they live in
`app.search.*` and run against Meilisearch.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import Select, column, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import JobPosting
from app.records import language_of, normalize, redact
from app.schemas.job import SalaryStats, StatsResponse

_LIFECYCLE_COLUMNS = (
    "source_job_id", "first_seen", "last_seen", "closed", "likely_duplicate", "excerpt",
)


async def select_postings(session: AsyncSession) -> Select:
    """SELECT every column the current schema has. Re-checked on each call, so
    a migration applied while the API is running is picked up immediately."""
    present = set(
        await session.scalars(
            text(
                "SELECT attname FROM pg_attribute WHERE attrelid = "
                "to_regclass('job_postings') AND attnum > 0 AND NOT attisdropped"
            )
        )
    )
    extra = [column(name) for name in _LIFECYCLE_COLUMNS if name in present]
    return select(*JobPosting.__table__.c, *extra).select_from(JobPosting.__table__)


async def _get_one(session: AsyncSession, condition) -> dict[str, Any] | None:
    stmt = (await select_postings(session)).where(condition)
    row = (await session.execute(stmt)).mappings().one_or_none()
    return None if row is None else normalize(row)


async def get_by_id(session: AsyncSession, job_id: int) -> dict[str, Any] | None:
    return await _get_one(session, JobPosting.id == job_id)


async def get_by_record_id(session: AsyncSession, record_id: str) -> dict[str, Any] | None:
    return await _get_one(session, JobPosting.record_id == record_id)


async def stats(session: AsyncSession) -> StatsResponse:
    """Aggregate counts + salary statistics across open listings."""
    stmt = await select_postings(session)
    has_closed = "closed" in [c.name for c in stmt.selected_columns]
    open_only = "closed IS NOT TRUE" if has_closed else "TRUE"

    rows = await session.execute(
        select(JobPosting.source, JobPosting.language, JobPosting.title).where(text(open_only))
    )
    by_source: Counter[str] = Counter()
    by_language: Counter[str] = Counter()
    for source, language, title in rows:
        by_source[source] += 1
        by_language[language_of(language, redact(title))] += 1

    # job_category is a JSONB array → unnest to text rows before counting.
    cat_rows = await session.execute(
        text(
            f"""
            SELECT category, COUNT(*) AS cnt
            FROM (
                SELECT jsonb_array_elements_text(job_category) AS category
                FROM job_postings
                WHERE jsonb_typeof(job_category) = 'array' AND {open_only}
            ) AS s
            GROUP BY category
            ORDER BY cnt DESC
            """
        )
    )
    by_category: dict[str, int] = {row.category: int(row.cnt) for row in cat_rows}

    # Salary aggregates — only parsed yearly rows are comparable.
    salary_row = await session.execute(
        text(
            f"""
            SELECT
                MIN((salary->>'min')::numeric) AS min_salary,
                MAX((salary->>'max')::numeric) AS max_salary,
                AVG(((salary->>'min')::numeric + (salary->>'max')::numeric) / 2.0)
                    AS avg_salary,
                COUNT(*) AS sample_size
            FROM job_postings
            WHERE salary->>'unit' = 'yearly'
              AND (salary->>'parsed')::bool IS TRUE
              AND (salary->>'min') IS NOT NULL
              AND (salary->>'max') IS NOT NULL
              AND {open_only}
            """
        )
    )
    r = salary_row.one()
    salary_stats = SalaryStats(
        min_salary=float(r.min_salary) if r.min_salary is not None else None,
        max_salary=float(r.max_salary) if r.max_salary is not None else None,
        avg_salary=float(r.avg_salary) if r.avg_salary is not None else None,
        sample_size=int(r.sample_size or 0),
    )

    return StatsResponse(
        total_jobs=sum(by_source.values()),
        by_source=dict(by_source.most_common()),
        by_language=dict(by_language.most_common()),
        by_category=by_category,
        salary_stats=salary_stats,
    )


async def max_updated_at(session: AsyncSession):
    return await session.scalar(select(func.max(JobPosting.updated_at)))
