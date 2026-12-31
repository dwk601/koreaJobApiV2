"""Turn a ``job_postings`` row (legacy or upgraded schema) into safe API fields.

Every read path (detail, sync, cached hits) goes through here, so legacy full
text, contact details and unrestricted metadata never leave the API.
"""
from __future__ import annotations

import html
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

EXCERPT_MAX = 280
LANGUAGES = ("korean", "english", "bilingual")
UNTITLED = "Untitled listing"

_EMAIL = re.compile(
    r"[\w.+-]{1,64}(?:@|＠|\s?[\[(]\s?at\s?[\])]\s?)[\w-]{1,64}"
    r"(?:(?:\.|\s?[\[(]\s?dot\s?[\])]\s?)[\w-]{1,64})+",
    re.IGNORECASE,
)
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3,4}[\s.-]?\d{4}(?!\d)")
_TAG = re.compile(r"<[^>]*>")
_UNSAFE_PARAM = re.compile(
    r"utm_.*|token|access_token|api_key|auth|session|sessionid|sid|password|email|phone",
    re.IGNORECASE,
)
_META_KEYS = frozenset(
    {"schema_version", "source", "source_job_id", "native_id", "record_id",
     "run_id", "section", "list_url", "detail_status"}
)


def redact(value: Any) -> str | None:
    """Plain text without emails or phone numbers; ``None`` when nothing is left."""
    if not isinstance(value, str):
        return None
    text = html.unescape(value).replace("%40", "@")
    text = _PHONE.sub("", _EMAIL.sub("", text))
    return " ".join(text.split()) or None


def safe_link(value: Any) -> str | None:
    """Keep an http(s) source link, minus credentials and tracking parameters."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    netloc = parts.netloc.rsplit("@", 1)[-1]
    query = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in query if not _UNSAFE_PARAM.fullmatch(k)]
    encoded = parts.query if kept == query else urlencode(kept)
    link = urlunsplit((parts.scheme, netloc, parts.path, encoded, parts.fragment))
    return None if _EMAIL.search(unquote(unquote(link))) else link


def language_of(language: Any, title: str | None) -> str:
    """Keep a valid language; otherwise infer it from the (redacted) title."""
    if language in LANGUAGES:
        return language
    if title and re.search("[가-힣]", title):
        return "bilingual" if re.search("[A-Za-z]{3,}", title) else "korean"
    return "english"


def _cut(text: str, limit: int) -> str | None:
    if len(text) <= limit:
        return text
    if limit < 2:
        return None
    head = text[: limit - 1]
    if " " in head[limit // 2 :]:
        head = head.rsplit(" ", 1)[0]
    return head.rstrip() + "…"


def excerpt_of(row: Mapping[str, Any]) -> str | None:
    """The stored excerpt, else a genuinely shortened one from legacy text."""
    if stored := redact(row.get("excerpt")):
        return _cut(stored, EXCERPT_MAX)
    raw = row.get("description")
    text = redact(_TAG.sub(" ", html.unescape(raw))) if isinstance(raw, str) else None
    if not text:
        return None
    # At most two thirds, so a short description is never returned whole.
    return _cut(text, min(EXCERPT_MAX, len(text) * 2 // 3))


def _number(value: Any) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _meta(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    safe: dict[str, Any] = {}
    for key, item in value.items():
        if key not in _META_KEYS:
            continue
        if key == "list_url":
            item = safe_link(item)
        elif isinstance(item, str):
            item = redact(item)
        if isinstance(item, (str, int)):
            safe[key] = item
    return safe or None


def normalize(row: Mapping[str, Any]) -> dict[str, Any]:
    """Map a row to the detail contract. Missing new columns get legacy fallbacks."""
    title = redact(row.get("title")) or UNTITLED
    location = row.get("location") if isinstance(row.get("location"), dict) else {}
    salary = row.get("salary") if isinstance(row.get("salary"), dict) else {}
    categories = row.get("job_category") if isinstance(row.get("job_category"), list) else []
    excerpt = excerpt_of(row)
    scraped_at: datetime = row["scraped_at"]
    created_at: datetime = row.get("created_at") or scraped_at

    return {
        "id": row["id"],
        "record_id": row["record_id"],
        "source": row["source"],
        "title": title,
        "company": redact(row.get("company")),
        "company_inferred": bool(row.get("company_inferred")),
        "location": {k: redact(location.get(k)) for k in ("raw", "city", "state")},
        "salary": {
            "min": _number(salary.get("min")),
            "max": _number(salary.get("max")),
            "unit": redact(salary.get("unit")),
            "currency": redact(salary.get("currency")),
            "parsed": salary.get("parsed") is True,
            "raw": redact(salary.get("raw")),
        },
        "description": excerpt,
        "excerpt": excerpt,
        "description_length": len(excerpt or ""),
        "job_category": [c for c in categories if isinstance(c, str)],
        "language": language_of(row.get("language"), title),
        "post_date": row.get("post_date"),
        "post_date_raw": redact(row.get("post_date_raw")),
        "link": safe_link(row.get("link")),
        "contact": None,
        "scraped_at": scraped_at,
        "meta": _meta(row.get("meta")),
        "created_at": created_at,
        "updated_at": row.get("updated_at") or scraped_at,
        "source_job_id": redact(row.get("source_job_id")),
        "first_seen": row.get("first_seen") or min(created_at, scraped_at),
        "last_seen": row.get("last_seen") or scraped_at,
        "closed": bool(row.get("closed")),
        "likely_duplicate": bool(row.get("likely_duplicate")),
    }
