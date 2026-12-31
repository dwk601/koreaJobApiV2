"""Pydantic v2 response/request schemas for job endpoints.

Detail + stats shapes are defined here (Task 3). List/search/facets/suggest
schemas are added in Tasks 6–8.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.records import (
    clean_counts,
    clean_excerpt,
    clean_list,
    clean_meta,
    clean_title,
    identifier,
    redact,
    safe_link,
)

# Response fields sanitize themselves, so fresh rows, cached JSON and hits from
# an index written by an older release all pass the same boundary.
Text = Annotated[str | None, BeforeValidator(redact)]
Title = Annotated[str, BeforeValidator(clean_title)]
Excerpt = Annotated[str | None, BeforeValidator(clean_excerpt)]
Identifier = Annotated[str | None, BeforeValidator(identifier)]
RequiredIdentifier = Annotated[str, BeforeValidator(lambda v: identifier(v) or "")]
Counts = Annotated[dict[str, int], BeforeValidator(clean_counts)]


class _Out(BaseModel):
    # A validation error must never carry row content into the logs.
    model_config = ConfigDict(hide_input_in_errors=True)


class LocationOut(_Out):
    """Flattened view of the JSONB `location` column."""

    raw: Text = None
    city: Text = None
    state: Text = None


class SalaryOut(_Out):
    """Flattened view of the JSONB `salary` column."""

    min: float | None = None
    max: float | None = None
    unit: Text = None
    currency: Text = None
    parsed: bool = False
    raw: Text = None


class JobDetail(_Out):
    """Full detail response, built by :func:`app.records.normalize`.

    ``description`` mirrors ``excerpt`` for older clients; ``contact`` is
    always null.
    """

    id: int
    record_id: RequiredIdentifier
    source: RequiredIdentifier
    title: Title
    company: Text
    company_inferred: bool
    location: LocationOut
    salary: SalaryOut
    description: Excerpt
    excerpt: Excerpt
    description_length: int
    job_category: Annotated[list[str], BeforeValidator(clean_list)]
    language: Literal["korean", "english", "bilingual"]
    post_date: date | None
    post_date_raw: Text
    link: Annotated[str | None, BeforeValidator(safe_link)]
    contact: Annotated[None, BeforeValidator(lambda _: None)] = None
    scraped_at: datetime
    meta: Annotated[dict | None, BeforeValidator(clean_meta)]
    created_at: datetime
    updated_at: datetime
    source_job_id: Identifier
    first_seen: datetime
    last_seen: datetime
    closed: bool
    likely_duplicate: bool

    @model_validator(mode="after")
    def mirror_excerpt(self) -> Self:
        # Never trust an independently cached legacy body or its original length.
        self.description = self.excerpt
        self.description_length = len(self.excerpt or "")
        return self


class SalaryStats(_Out):
    """Aggregated salary statistics (yearly parsed rows only)."""

    min_salary: float | None = None
    max_salary: float | None = None
    avg_salary: float | None = None
    sample_size: int = 0


class StatsResponse(_Out):
    """Aggregated counts and salary stats across the whole table."""

    total_jobs: int
    by_source: Counts = Field(default_factory=dict)
    by_language: Counts = Field(default_factory=dict)
    by_category: Counts = Field(default_factory=dict)
    salary_stats: SalaryStats = Field(default_factory=SalaryStats)


# ─────────────── Search / list DTOs (Task 6) ───────────────


class JobListQuery(BaseModel):
    """Query-string parameters for ``GET /api/v1/jobs``.

    FastAPI expands a Pydantic model into individual query params when used
    via ``Annotated[JobListQuery, Query()]``.
    """

    model_config = ConfigDict(extra="ignore")

    q: str | None = None

    source: list[str] | None = None
    language: str | None = None
    job_category: list[str] | None = None
    location_state: str | None = None
    location_city: str | None = None

    salary_min: float | None = None
    salary_max: float | None = None
    salary_unit: str | None = None
    salary_currency: str | None = None

    post_date_from: date | None = None
    post_date_to: date | None = None
    company_inferred: bool | None = None

    sort: str | None = None  # relevance|newest|salary_high|salary_low|company_az
    cursor: str | None = None
    limit: int = Field(default=20, ge=1, le=100)

    def resolved_sort(self) -> str:
        """Fall back: relevance when ``q`` is present, else ``newest``."""
        if self.sort:
            return self.sort
        return "relevance" if (self.q and self.q.strip()) else "newest"


class JobSummary(_Out):
    """Lean row for list/search responses."""

    id: int
    record_id: RequiredIdentifier
    title: Title
    company: Text = None
    company_inferred: bool = False
    location_city: Text = None
    location_state: Text = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_unit: Text = None
    salary_currency: Text = None
    language: Literal["korean", "english", "bilingual"]
    post_date: date | None = None
    source: RequiredIdentifier
    likely_duplicate: bool = False


class Facets(_Out):
    """Counts for the current filter context."""

    source: Counts = Field(default_factory=dict)
    language: Counts = Field(default_factory=dict)
    job_category: Counts = Field(default_factory=dict)
    location_state: Counts = Field(default_factory=dict)
    salary_bucket: Counts = Field(default_factory=dict)


class FacetsResponse(_Out):
    """Response for ``GET /api/v1/jobs/facets``.

    Identical fields to :class:`Facets` plus a total count of hits that
    satisfied the filter context (useful as a denominator in the UI).
    """

    facets: Facets
    total_estimated: int = 0


class JobFacetsQuery(BaseModel):
    """Query params for ``GET /api/v1/jobs/facets``.

    Same filter fields as :class:`JobListQuery` minus pagination/sort/q — this
    endpoint only produces counts.
    """

    model_config = ConfigDict(extra="ignore")

    source: list[str] | None = None
    language: str | None = None
    job_category: list[str] | None = None
    location_state: str | None = None
    location_city: str | None = None

    salary_min: float | None = None
    salary_max: float | None = None
    salary_unit: str | None = None
    salary_currency: str | None = None

    post_date_from: date | None = None
    post_date_to: date | None = None
    company_inferred: bool | None = None


class JobListResponse(_Out):
    """Response for ``GET /api/v1/jobs``."""

    items: list[JobSummary]
    facets: Facets
    next_cursor: str | None = None
    total_estimated: int = 0


# ─────────────── Suggest (Task 7) ───────────────


class Suggestion(_Out):
    value: Annotated[str, BeforeValidator(lambda v: redact(v) or "")]
    type: str  # "title" | "company"


class SuggestResponse(_Out):
    items: list[Suggestion] = Field(default_factory=list)
