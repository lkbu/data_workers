"""Official Warsaw Stock Exchange (GPW) ESPI/EBI disclosure fetcher."""

from datetime import datetime, timedelta, timezone, tzinfo
from html.parser import HTMLParser
import logging
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from rss_fetcher import FetchedNewsItem, FetchResult

logger = logging.getLogger(__name__)

GPW_BASE_URL = "https://www.gpw.pl/"
GPW_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
}

_ISSUER_ISIN_PATTERN = re.compile(r"^(.*?)\s*\(([A-Z]{2}[A-Z0-9]{9}[0-9])\)\s*$")


def find_last_sunday(year: int, month: int) -> int:
    """Return the day-of-month of the last Sunday in a given year and month."""
    if month == 12:
        next_month = datetime(year + 1, 1, 1)
    else:
        next_month = datetime(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() + 1) % 7
    return last_day.day - offset


def resolve_warsaw_tz(naive_dt: datetime) -> tzinfo:
    """Return Europe/Warsaw tzinfo, with an EU CET/CEST fallback when tzdata is absent."""
    try:
        return ZoneInfo("Europe/Warsaw")
    except ZoneInfoNotFoundError:
        march_switch = datetime(
            naive_dt.year, 3, find_last_sunday(naive_dt.year, 3), 2, 0, 0
        )
        october_switch = datetime(
            naive_dt.year, 10, find_last_sunday(naive_dt.year, 10), 3, 0, 0
        )
        if march_switch <= naive_dt < october_switch:
            return timezone(timedelta(hours=2), name="CEST")
        return timezone(timedelta(hours=1), name="CET")


def parse_warsaw_timestamp(raw_date: str) -> datetime | None:
    """Parse GPW 'DD-MM-YYYY HH:MM:SS' timestamp (Europe/Warsaw) into UTC datetime."""
    cleaned = raw_date.strip()
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            naive = datetime.strptime(cleaned, fmt)
            local_dt = naive.replace(tzinfo=resolve_warsaw_tz(naive))
            return local_dt.astimezone(timezone.utc)
        except ValueError:
            continue
    logger.warning("Could not parse GPW ESPI/EBI timestamp: %r", raw_date)
    return None


def parse_issuer_and_isin(raw_name: str) -> tuple[str, str | None]:
    """Split 'MONNARI TRADE SPÓŁKA AKCYJNA (PLMNRTR00012)' into (issuer, isin)."""
    cleaned = " ".join(raw_name.split())
    match = _ISSUER_ISIN_PATTERN.match(cleaned)
    if match:
        return (match.group(1).strip(), match.group(2).upper())
    return (cleaned, None)


def extract_geru_id(href: str) -> str | None:
    """Extract canonical GPW report identifier (geru_id) from a komunikat link."""
    parsed = urlparse(href)
    values = parse_qs(parsed.query).get("geru_id")
    if values and values[0].strip():
        return values[0].strip()
    return None


class _GPWKomunikatyHTMLParser(HTMLParser):
    """Parse `<ul id="search-result"><li>...</li></ul>` blocks from gpw.pl/komunikaty."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[dict[str, str]] = []
        self._in_ul = False
        self._ul_depth = 0
        self._in_li = False
        self._li_depth = 0
        self._in_date_span = False
        self._in_name_strong = False
        self._in_name_anchor = False
        self._in_paragraph = False
        self._current: dict[str, Any] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        lower = tag.lower()

        if lower == "ul" and attr_map.get("id") == "search-result":
            self._in_ul = True
            self._ul_depth = 1
            return

        if not self._in_ul:
            return

        if lower == "ul":
            self._ul_depth += 1
            return

        if lower == "li" and not self._in_li:
            self._in_li = True
            self._li_depth = 1
            self._current = {
                "meta_parts": [],
                "name_parts": [],
                "subject_parts": [],
                "href": "",
            }
            return

        if not self._in_li:
            return

        if lower == "li":
            self._li_depth += 1
        elif lower == "span" and "date" in attr_map.get("class", "").split():
            self._in_date_span = True
        elif lower == "strong" and "name" in attr_map.get("class", "").split():
            self._in_name_strong = True
        elif lower == "a" and self._in_name_strong:
            self._in_name_anchor = True
            if attr_map.get("href"):
                self._current["href"] = attr_map["href"].strip()
        elif lower == "p":
            self._in_paragraph = True

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if not self._in_ul:
            return

        if lower == "ul":
            self._ul_depth -= 1
            if self._ul_depth <= 0:
                self._in_ul = False
            return

        if not self._in_li:
            return

        if lower == "span" and self._in_date_span:
            self._in_date_span = False
        elif lower == "a" and self._in_name_anchor:
            self._in_name_anchor = False
        elif lower == "strong" and self._in_name_strong:
            self._in_name_strong = False
        elif lower == "p" and self._in_paragraph:
            self._in_paragraph = False
        elif lower == "li":
            self._li_depth -= 1
            if self._li_depth <= 0:
                self._in_li = False
                meta = " ".join("".join(self._current["meta_parts"]).split())
                name = " ".join("".join(self._current["name_parts"]).split())
                subject = " ".join("".join(self._current["subject_parts"]).split())
                href = str(self._current.get("href") or "").strip()
                if name or subject:
                    self.entries.append(
                        {
                            "meta": meta,
                            "name": name,
                            "subject": subject,
                            "href": href,
                        }
                    )

    def handle_data(self, data: str) -> None:
        if not self._in_li:
            return
        if self._in_date_span:
            self._current["meta_parts"].append(data)
        elif self._in_name_anchor or self._in_name_strong:
            self._current["name_parts"].append(data)
        elif self._in_paragraph:
            self._current["subject_parts"].append(data)


def parse_gpw_komunikaty_html(
    html_text: str,
    base_url: str = GPW_BASE_URL,
) -> list[FetchedNewsItem]:
    """Parse GPW ESPI/EBI disclosure HTML into normalized FetchedNewsItem objects."""
    parser = _GPWKomunikatyHTMLParser()
    parser.feed(html_text)
    parser.close()

    items: list[FetchedNewsItem] = []
    for entry in parser.entries:
        meta_parts = [part.strip() for part in entry["meta"].split("|") if part.strip()]
        raw_date = meta_parts[0] if len(meta_parts) >= 1 else ""
        report_kind = meta_parts[1] if len(meta_parts) >= 2 else ""
        channel = meta_parts[2] if len(meta_parts) >= 3 else "ESPI"
        report_number = meta_parts[3] if len(meta_parts) >= 4 else ""

        published_at = parse_warsaw_timestamp(raw_date) if raw_date else None
        issuer_name, isin = parse_issuer_and_isin(entry["name"])
        subject = entry["subject"]
        href = entry["href"]
        full_url = urljoin(base_url, href) if href else None
        geru_id = extract_geru_id(href) if href else None

        if geru_id:
            external_id = f"geru:{geru_id}"
        elif full_url:
            external_id = full_url
        else:
            external_id = f"{raw_date}|{issuer_name}|{report_number}|{subject}"

        issuer_label = f"{issuer_name} ({isin})" if isin else issuer_name
        if subject:
            title = f"[{channel}] {issuer_label}: {subject}"
        else:
            title = f"[{channel}] {issuer_label}"

        body_segments = [
            segment
            for segment in (report_kind, channel, report_number, issuer_label, subject)
            if segment
        ]
        body_text = " | ".join(body_segments)

        raw_payload: dict[str, Any] = {
            "geru_id": geru_id,
            "issuer_name": issuer_name,
            "isin": isin,
            "channel": channel,
            "report_kind": report_kind,
            "report_number": report_number,
            "subject": subject,
            "raw_meta": entry["meta"],
        }

        items.append(
            FetchedNewsItem(
                external_id=external_id,
                title=title,
                body_text=body_text,
                url=full_url,
                published_at=published_at,
                language="pl",
                raw_payload=raw_payload,
            )
        )

    return items


async def fetch_gpw_espi(
    client: httpx.AsyncClient,
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout: float = 10.0,
) -> FetchResult:
    """Fetch official GPW ESPI/EBI company disclosures from gpw.pl/komunikaty."""
    headers = dict(GPW_BROWSER_HEADERS)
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
        logger.debug("GPW ESPI/EBI page not modified (HTTP 304): %s", url)
        return FetchResult(
            not_modified=True,
            etag=response_etag,
            last_modified=response_last_modified,
            ingested_at=ingested_at,
            items=[],
        )

    response.raise_for_status()
    items = parse_gpw_komunikaty_html(response.text, base_url=url)
    logger.debug("Fetched %d GPW ESPI/EBI disclosures from %s", len(items), url)
    return FetchResult(
        not_modified=False,
        etag=response_etag,
        last_modified=response_last_modified,
        ingested_at=ingested_at,
        items=items,
    )
