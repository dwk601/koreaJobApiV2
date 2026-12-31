"""Map normalized job records into flattened Meilisearch documents.

The Meili document shape must match the attributes declared in
``app.search.index_config`` (filterable / sortable / searchable). Input is the
output of :func:`app.records.normalize`, so only excerpts and redacted facts
are ever indexed.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

from app.search.index_config import DOCUMENT_VERSION


def _midnight_ts(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=UTC).timestamp())


def to_meili_doc(job: dict[str, Any]) -> dict[str, Any]:
    """Produce the canonical Meili document for ``job``."""
    post_date = job["post_date"]
    location, salary = job["location"], job["salary"]
    return {
        "id": job["id"],
        "sanitized_version": DOCUMENT_VERSION,
        "record_id": job["record_id"],
        "source": job["source"],
        "title": job["title"],
        "company": job["company"],
        "company_inferred": job["company_inferred"],
        "description": job["excerpt"] or "",
        "language": job["language"],
        "post_date_ts": _midnight_ts(post_date) if post_date else 0,
        # Recency: the posting date, else the immutable first observation, so
        # re-scraping never makes an old undated listing look new.
        "freshness_ts": (
            _midnight_ts(post_date) if post_date else int(job["first_seen"].timestamp())
        ),
        "location_city": location["city"],
        "location_state": location["state"],
        "salary_min": salary["min"],
        "salary_max": salary["max"],
        "salary_unit": salary["unit"],
        "salary_currency": salary["currency"],
        "job_category": job["job_category"],
        "likely_duplicate": job["likely_duplicate"],
        "link": job["link"],
    }
