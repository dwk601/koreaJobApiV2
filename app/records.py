"""Turn a ``job_postings`` row (legacy or upgraded schema) into safe API fields.

Every read path (detail, sync, cached hits) goes through here, so legacy full
text, contact details and unrestricted metadata never leave the API.
"""
from __future__ import annotations

import html
import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

EXCERPT_MAX = TITLE_MAX = 280
LANGUAGES = ("korean", "english", "bilingual")
UNTITLED = "Untitled listing"

# Shared with ETL. Fail closed on excessive nesting rather than spending an
# unbounded number of passes decoding a listing or leaving a hidden address.
_DECODE_PASSES = 8
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u00ad\u180e\u200b\u200c\u200d\u200e\u200f\u2060\ufeff"))
_INLINE_TAG = re.compile(
    r"<!--.*?-->|</?(?:a|abbr|acronym|b|bdi|bdo|big|cite|code|data|del|dfn|em|font|i|ins|kbd|label"
    r"|mark|q|s|samp|small|span|strike|strong|sub|sup|time|tt|u|var|wbr)(?![A-Za-z0-9])[^<>]*>",
    re.IGNORECASE | re.DOTALL,
)
_TAG = re.compile(r"</?(?!(?:at|dot) *>)[a-z][^<>]*>", re.IGNORECASE)
# Patterns run on whitespace-collapsed text, so " ?" covers any spacing.
_LOCAL = r"[\w.+%-]{1,64}"
_AT = r"(?: ?,? ?[@＠] ?,? ?| ?[\[({<] ?(?:[@＠]|at|골뱅이) ?[\])}>] ?| ?골뱅이 ?| at )"
_LABEL = r"[\w-]{1,63}"
_TLD = r"(?:[^\W\d_]{2,24}|[가-힣])(?![^\W\d_])"
_DOT = r"(?: ?[.．。,]| \. | ?[\[({<] ?(?:dot|\.) ?[\])}>] ?| (?:dot|점|닷) )"
# A spaced comma or period may just separate prose (e.g. Duluth, GA).
_SPACED = r" ?(?:\. ?,?|, ?\.?) ?(?:com|net|org|edu|gov|biz|info|dev|io|ai|co|kr|us|컴|한국)\b"
# A line break can split the final domain label. Allow one collapsed gap
# there, without joining ordinary words elsewhere in the listing.
_EMAIL = re.compile(
    rf"{_LOCAL}{_AT}(?:{_LABEL}(?:{_DOT}|[.,] )){{0,5}}"
    rf"{_LABEL}(?: {_LABEL})?(?:{_DOT}{_TLD}|{_SPACED}| ?닷 ?컴)"
    r"|[A-Za-z0-9._+-]{1,64} ?골뱅이 ?[A-Za-z0-9-]{2,63}",
    re.IGNORECASE,
)
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3,4}[\s.-]?\d{4}(?!\d)")
_IDENTIFIER = re.compile(r"[\w.:-]{1,160}")
_UNSAFE_PARAM = re.compile(
    r"utm_.*|token|access_token|api_key|auth|session|sessionid|sid|password|email|phone",
    re.IGNORECASE,
)


def _decode(text: str) -> str | None:
    """Undo entities, percent-encoding, zero-width characters and markup."""
    for _ in range(_DECODE_PASSES):
        decoded = _INLINE_TAG.sub("", unquote(html.unescape(text)).translate(_ZERO_WIDTH))
        if decoded == text:
            return " ".join(_TAG.sub(" ", text).split())
        text = decoded
    return None


def redact(value: Any) -> str | None:
    """Plain text without emails or phone numbers; ``None`` when nothing is left.

    For free text only: identifiers go through :func:`identifier`.
    """
    if not isinstance(value, str):
        return None
    text = _PHONE.sub("", _EMAIL.sub(" ", _decode(value) or ""))
    return " ".join(text.split()) or None


def identifier(value: Any) -> str | None:
    """An ID validated by format (never redacted: many look like phone numbers)."""
    text = str(value) if type(value) is int else value
    if isinstance(text, str) and _IDENTIFIER.fullmatch(text) and not _EMAIL.search(text):
        return text
    return None


def clean_title(value: Any) -> str:
    return _cut(redact(value) or UNTITLED, TITLE_MAX)


def clean_excerpt(value: Any) -> str | None:
    text = redact(value)
    return _cut(text, EXCERPT_MAX) if text else None


def clean_list(value: Any) -> list[str]:
    items = value if isinstance(value, list) else []
    return [text for text in map(redact, items) if text]


def clean_counts(value: Any) -> dict[str, int]:
    """Sanitize aggregate keys (facet and stats buckets), merging collisions."""
    counts: Counter[str] = Counter()
    for key, count in (value or {}).items():
        if safe := redact(key):
            counts[safe] += count
    return dict(counts)


def safe_link(value: Any) -> str | None:
    """Keep an http(s) source link, minus credentials and tracking parameters."""
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value.strip())
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    netloc = parts.netloc.rsplit("@", 1)[-1]
    query = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in query if not _UNSAFE_PARAM.fullmatch(k)]
    encoded = parts.query if kept == query else urlencode(kept)
    link = urlunsplit((parts.scheme, netloc, parts.path, encoded, parts.fragment))
    # Form queries also use '+' for spaces. Check retained keys as well as values.
    for part in (link, *(item for pair in kept for item in pair)):
        text = _decode(part)
        if text is None or _EMAIL.search(text):
            return None
        if "+" in text and _EMAIL.search(text.replace("+", " ")):
            return None
    return link


def clean_meta(value: Any) -> dict[str, Any] | None:
    """Keep only the ETL contract's metadata keys, each in its expected form."""
    if not isinstance(value, dict):
        return None
    checks = {
        "schema_version": identifier, "source": identifier, "source_job_id": identifier,
        "record_id": identifier, "run_id": identifier, "section": redact,
        "list_url": safe_link, "detail_status": _status,
    }
    safe = {key: check(value[key]) for key, check in checks.items() if key in value}
    return {key: item for key, item in safe.items() if item is not None} or None


def _status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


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
    stored = redact(row.get("excerpt"))
    text = redact(row.get("description"))
    if stored and stored != text:
        return _cut(stored, EXCERPT_MAX)
    if not text:
        return None
    # At most two thirds, so a short description is never returned whole.
    return _cut(text, min(EXCERPT_MAX, len(text) * 2 // 3))


def _number(value: Any) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def normalize(row: Mapping[str, Any]) -> dict[str, Any]:
    """Map a row to the detail contract. Missing new columns get legacy fallbacks."""
    title = clean_title(row.get("title"))
    location = row.get("location") if isinstance(row.get("location"), dict) else {}
    salary = row.get("salary") if isinstance(row.get("salary"), dict) else {}
    excerpt = excerpt_of(row)
    scraped_at: datetime = row["scraped_at"]
    created_at: datetime = row.get("created_at") or scraped_at

    return {
        "id": row["id"],
        "record_id": identifier(row["record_id"]) or "",
        "source": identifier(row["source"]) or "",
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
        "job_category": clean_list(row.get("job_category")),
        "language": language_of(row.get("language"), title),
        "post_date": row.get("post_date"),
        "post_date_raw": redact(row.get("post_date_raw")),
        "link": safe_link(row.get("link")),
        "contact": None,
        "scraped_at": scraped_at,
        "meta": clean_meta(row.get("meta")),
        "created_at": created_at,
        "updated_at": row.get("updated_at") or scraped_at,
        "source_job_id": identifier(row.get("source_job_id")),
        "first_seen": row.get("first_seen") or min(created_at, scraped_at),
        "last_seen": row.get("last_seen") or scraped_at,
        "closed": bool(row.get("closed")),
        "likely_duplicate": bool(row.get("likely_duplicate")),
    }
