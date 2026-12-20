"""Async RSS/Atom fetcher with conditional HTTP headers and immediate UTC timestamping."""

import calendar
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import httpx

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; StockNewsPoller/1.0; +https://github.com/data_workers)"
)
_TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid")


@dataclass(frozen=True)
class FetchedNewsItem:
    """Normalized news or regulatory disclosure item produced by any fetcher."""

    external_id: str
    title: str
    body_text: str | None
    url: str | None
    published_at: datetime | None
    language: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class FetchResult:
    """Result envelope returned by a source fetcher."""

    not_modified: bool
    etag: str | None
    last_modified: str | None
    ingested_at: datetime
    items: list[FetchedNewsItem]


class _HTMLTextExtractor(HTMLParser):
    """Lightweight HTML-to-plain-text parser ignoring script and style blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style"):
            self._skip_depth += 1
        elif lower in ("p", "br", "div", "li", "tr"):
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_plain_text(self) -> str:
        return " ".join("".join(self._chunks).split())


def compute_item_hash(source_type: str, canonical_id: str) -> str:
    """Compute SHA-256 hex digest of '<source_type>:<canonical_id>'."""
    payload = f"{source_type.strip().lower()}:{canonical_id.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def strip_html_tags(raw_html: str) -> str:
    """Strip HTML tags and collapse whitespace into clean plain text."""
    if not raw_html:
        return ""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_plain_text()


def normalize_article_url(url: str | None) -> str | None:
    """Remove tracking query parameters (e.g. utm_*) for stable deduplication."""
    if not url or not url.strip():
        return None
    parts = urlsplit(url.strip())
    if not parts.query:
        return url.strip()
    filtered_params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_QUERY_PREFIXES)
    ]
    cleaned_query = urlencode(filtered_params)
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, cleaned_query, parts.fragment)
    )


def parse_entry_published_at(entry: dict[str, Any]) -> datetime | None:
    """Convert feedparser's published_parsed/updated_parsed struct_time to UTC datetime."""
    for field_name in ("published_parsed", "updated_parsed"):
        parsed_time = entry.get(field_name)
        if parsed_time is not None:
            try:
                timestamp = calendar.timegm(parsed_time)
                return datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except TypeError, ValueError, OverflowError:
                continue
    return None


def extract_canonical_id(
    entry: dict[str, Any],
    title: str,
    normalized_url: str | None,
    published_at: datetime | None,
) -> str:
    """Select the most stable canonical identifier for an RSS/Atom entry."""
    for field_name in ("id", "guid"):
        raw_id = entry.get(field_name)
        if isinstance(raw_id, str) and raw_id.strip():
            candidate = raw_id.strip()
            if candidate.startswith(("http://", "https://")):
                return normalize_article_url(candidate) or candidate
            return candidate

    if normalized_url:
        return normalized_url

    ts_part = published_at.isoformat() if published_at else ""
    return f"{title}|{ts_part}"


def extract_entry_body(entry: dict[str, Any]) -> str | None:
    """Extract clean plain-text body from RSS summary, description, or content blocks."""
    content_blocks = entry.get("content")
    if isinstance(content_blocks, list):
        parts = [
            strip_html_tags(block.get("value", ""))
            for block in content_blocks
            if isinstance(block, dict) and block.get("value")
        ]
        joined = " ".join(part for part in parts if part).strip()
        if joined:
            return joined

    for field_name in ("summary", "description"):
        raw_value = entry.get(field_name)
        if isinstance(raw_value, str) and raw_value.strip():
            cleaned = strip_html_tags(raw_value)
            if cleaned:
                return cleaned
    return None


def build_entry_raw_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """Serialize key RSS/Atom entry fields into a JSON-safe dictionary."""
    tags = []
    for tag in entry.get("tags", []) or []:
        if isinstance(tag, dict) and tag.get("term"):
            tags.append(str(tag["term"]))

    return {
        "id": entry.get("id") or entry.get("guid"),
        "title": entry.get("title"),
        "link": entry.get("link"),
        "published": entry.get("published") or entry.get("updated"),
        "author": entry.get("author"),
        "tags": tags,
    }


def parse_rss_content(
    content: bytes | str, default_language: str = "pl"
) -> list[FetchedNewsItem]:
    """Parse raw RSS/Atom bytes into normalized FetchedNewsItem records."""
    parsed = feedparser.parse(content)
    feed_meta = (
        parsed.get("feed", {})
        if isinstance(parsed, dict)
        else getattr(parsed, "feed", {})
    )
    raw_lang = ""
    if isinstance(feed_meta, dict):
        raw_lang = str(feed_meta.get("language") or "").strip()
    feed_language = raw_lang.split("-")[0].lower() if raw_lang else default_language

    items: list[FetchedNewsItem] = []
    for entry in parsed.entries:
        title = strip_html_tags(str(entry.get("title") or "")).strip()
        if not title:
            continue
        url = normalize_article_url(entry.get("link"))
        published_at = parse_entry_published_at(entry)
        external_id = extract_canonical_id(entry, title, url, published_at)
        body_text = extract_entry_body(entry)
        raw_payload = build_entry_raw_payload(entry)
        items.append(
            FetchedNewsItem(
                external_id=external_id,
                title=title,
                body_text=body_text,
                url=url,
                published_at=published_at,
                language=feed_language or default_language,
                raw_payload=raw_payload,
            )
        )
    return items


async def fetch_rss_feed(
    client: httpx.AsyncClient,
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout: float = 10.0,
) -> FetchResult:
    """Fetch an RSS/Atom feed using conditional HTTP headers and capture UTC ingested_at."""
    headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    response = await client.get(
        url,
        headers=headers,
        timeout=timeout,
        follow_redirects=True,
    )
    ingested_at = datetime.now(timezone.utc)

    response_etag = response.headers.get("ETag") or etag
    response_last_modified = response.headers.get("Last-Modified") or last_modified

    if response.status_code == 304:
        logger.debug("Feed not modified (HTTP 304): %s", url)
        return FetchResult(
            not_modified=True,
            etag=response_etag,
            last_modified=response_last_modified,
            ingested_at=ingested_at,
            items=[],
        )

    response.raise_for_status()
    items = parse_rss_content(response.content)
    logger.debug("Fetched %d RSS items from %s", len(items), url)
    return FetchResult(
        not_modified=False,
        etag=response_etag,
        last_modified=response_last_modified,
        ingested_at=ingested_at,
        items=items,
    )
