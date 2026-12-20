"""Unit tests for poller/rss_fetcher.py and poller/gpw_fetcher.py."""

import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfoNotFoundError

import httpx
import pytest
import time_machine

import gpw_fetcher
from gpw_fetcher import (
    extract_geru_id,
    fetch_gpw_espi,
    find_last_sunday,
    parse_gpw_komunikaty_html,
    parse_issuer_and_isin,
    parse_warsaw_timestamp,
    resolve_warsaw_tz,
)
from rss_fetcher import (
    compute_item_hash,
    extract_canonical_id,
    extract_entry_body,
    fetch_rss_feed,
    normalize_article_url,
    parse_entry_published_at,
    parse_rss_content,
    strip_html_tags,
)

SAMPLE_RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Bankier.pl - Komunikaty ze spolek</title>
    <language>pl-PL</language>
    <item>
      <title><![CDATA[CD PROJEKT S.A.: Raport biezacy]]></title>
      <link>https://www.bankier.pl/wiadomosc/cd-projekt-1.html?utm_source=RSS&amp;id=10</link>
      <guid>https://www.bankier.pl/wiadomosc/cd-projekt-1.html?utm_source=RSS&amp;id=10</guid>
      <description><![CDATA[<style>td { color: red; }</style><p>Spis tresci: <b>CDR</b> (PLOPTTC00011)</p>]]></description>
      <pubDate>Fri, 18 Dec 2026 21:30:00 +0100</pubDate>
      <category>ESPI</category>
    </item>
    <item>
      <title>   </title>
      <link>https://www.bankier.pl/empty</link>
    </item>
  </channel>
</rss>
"""

SAMPLE_GPW_HTML = """
<html>
<body>
<ul id="search-result" class="list">
  <div class="banner">Header outside li</div>
  <li style="padding: 15px 0;">
    <span class="date">18-12-2026 22:35:29 | Bieżący | ESPI | 170/2026</span>
    <strong class="name">
      <a href="komunikat?geru_id=502929&amp;title=Skup+akcji">
        MONNARI TRADE SPÓŁKA AKCYJNA (PLMNRTR00012)
      </a>
    </strong>
    <p>Skup akcji własnych</p>
    <ul><li>nested ignored</li></ul>
  </li>
  <li>
    <span class="date">15-07-2026 14:00:00 | Okresowy | EBI | 3/2026</span>
    <strong class="name">
      <a href="komunikat?title=BezId">SILVAIR INC.</a>
    </strong>
    <p></p>
  </li>
  <li>
    <span class="date">15-07-2026 14:05:00 | Bieżący | ESPI | 4/2026</span>
    <strong class="name">NO LINK CO (PLOPTTC00011)</strong>
    <p>Raport bez linku</p>
  </li>
</ul>
</body>
</html>
"""


def test_compute_item_hash_and_html_and_url_helpers() -> None:
    h1 = compute_item_hash("rss", "item-1")
    h2 = compute_item_hash(" RSS ", "item-1 ")
    assert len(h1) == 64
    assert h1 == h2

    assert strip_html_tags("") == ""
    assert (
        strip_html_tags("<script>x()</script><style>a{}</style><p>Hello<br/>world</p>")
        == "Hello world"
    )
    assert normalize_article_url(None) is None
    assert (
        normalize_article_url("https://ex.com/a?utm_source=rss&keep=1&gclid=9")
        == "https://ex.com/a?keep=1"
    )
    assert normalize_article_url("https://ex.com/plain") == "https://ex.com/plain"


def test_parse_entry_helpers_edge_cases() -> None:
    assert parse_entry_published_at({"published_parsed": "bad"}) is None
    assert (
        extract_entry_body({"content": [{"value": "<p>Body text</p>"}]}) == "Body text"
    )
    assert extract_entry_body({}) is None

    ts = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    assert extract_canonical_id({"id": "abc-1"}, "T", "https://ex.com", ts) == "abc-1"
    assert (
        extract_canonical_id({}, "T", "https://ex.com/news", ts)
        == "https://ex.com/news"
    )
    assert (
        extract_canonical_id({}, "Title Only", None, ts)
        == f"Title Only|{ts.isoformat()}"
    )


def test_parse_rss_content() -> None:
    items = parse_rss_content(SAMPLE_RSS)
    assert len(items) == 1
    item = items[0]
    assert item.title == "CD PROJEKT S.A.: Raport biezacy"
    assert item.url == "https://www.bankier.pl/wiadomosc/cd-projekt-1.html?id=10"
    assert item.external_id == item.url
    assert item.body_text == "Spis tresci: CDR (PLOPTTC00011)"
    assert item.published_at == datetime(2026, 12, 18, 20, 30, tzinfo=timezone.utc)
    assert item.language == "pl"
    assert item.raw_payload["tags"] == ["ESPI"]


@time_machine.travel("2026-12-19 21:00:00+00:00", tick=False)
def test_fetch_rss_feed_200_and_304() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(
            200,
            content=SAMPLE_RSS,
            headers={
                "ETag": '"v1"',
                "Last-Modified": "Sat, 19 Dec 2026 20:59:00 GMT",
            },
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res_200 = await fetch_rss_feed(
                client, "https://www.bankier.pl/rss/espi.xml"
            )
            assert res_200.not_modified is False
            assert res_200.etag == '"v1"'
            assert res_200.last_modified == "Sat, 19 Dec 2026 20:59:00 GMT"
            assert res_200.ingested_at == datetime(
                2026, 12, 19, 21, 0, tzinfo=timezone.utc
            )
            assert len(res_200.items) == 1

            res_304 = await fetch_rss_feed(
                client,
                "https://www.bankier.pl/rss/espi.xml",
                etag=res_200.etag,
                last_modified=res_200.last_modified,
            )
            assert res_304.not_modified is True
            assert res_304.items == []
            assert res_304.ingested_at == datetime(
                2026, 12, 19, 21, 0, tzinfo=timezone.utc
            )

    asyncio.run(_run())
    assert seen_headers[1]["if-none-match"] == '"v1"'
    assert seen_headers[1]["if-modified-since"] == "Sat, 19 Dec 2026 20:59:00 GMT"


@pytest.mark.parametrize(
    "year, month, expected_day",
    [
        (2026, 3, 29),
        (2026, 10, 25),
        (2026, 12, 27),
    ],
)
def test_find_last_sunday(year: int, month: int, expected_day: int) -> None:
    assert find_last_sunday(year, month) == expected_day


def test_warsaw_tz_fallback_cet_and_cest(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_missing(_key: str) -> None:
        raise ZoneInfoNotFoundError("no tzdata")

    monkeypatch.setattr(gpw_fetcher, "ZoneInfo", _raise_missing)
    winter_tz = resolve_warsaw_tz(datetime(2026, 12, 18, 22, 35, 29))
    summer_tz = resolve_warsaw_tz(datetime(2026, 7, 15, 14, 0, 0))
    assert winter_tz.tzname(None) == "CET"
    assert summer_tz.tzname(None) == "CEST"
    assert parse_warsaw_timestamp("18-12-2026 22:35:29") == datetime(
        2026, 12, 18, 21, 35, 29, tzinfo=timezone.utc
    )
    assert parse_warsaw_timestamp("15-07-2026 14:00:00") == datetime(
        2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc
    )
    assert parse_warsaw_timestamp("not-a-date") is None


def test_parse_gpw_komunikaty_html_and_helpers() -> None:
    assert parse_issuer_and_isin("CD PROJEKT S.A. (PLOPTTC00011)") == (
        "CD PROJEKT S.A.",
        "PLOPTTC00011",
    )
    assert parse_issuer_and_isin("SILVAIR INC.") == ("SILVAIR INC.", None)
    assert extract_geru_id("komunikat?geru_id=502929&title=Test") == "502929"
    assert extract_geru_id("komunikat?title=Test") is None

    items = parse_gpw_komunikaty_html(SAMPLE_GPW_HTML)
    assert len(items) == 3

    first = items[0]
    assert first.external_id == "geru:502929"
    assert (
        first.title
        == "[ESPI] MONNARI TRADE SPÓŁKA AKCYJNA (PLMNRTR00012): Skup akcji własnych"
    )
    assert first.url == "https://www.gpw.pl/komunikat?geru_id=502929&title=Skup+akcji"
    assert first.published_at == datetime(2026, 12, 18, 21, 35, 29, tzinfo=timezone.utc)
    assert first.raw_payload["isin"] == "PLMNRTR00012"
    assert first.raw_payload["channel"] == "ESPI"
    assert first.raw_payload["report_number"] == "170/2026"

    second = items[1]
    assert second.external_id == "https://www.gpw.pl/komunikat?title=BezId"
    assert second.title == "[EBI] SILVAIR INC."

    third = items[2]
    assert third.url is None
    assert "NO LINK CO" in third.external_id


@time_machine.travel("2026-12-19 21:15:00+00:00", tick=False)
def test_fetch_gpw_espi_200_and_304() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == '"gpw1"':
            return httpx.Response(304, headers={"ETag": '"gpw1"'})
        return httpx.Response(
            200,
            text=SAMPLE_GPW_HTML,
            headers={
                "ETag": '"gpw1"',
                "Last-Modified": "Sat, 19 Dec 2026 21:00:00 GMT",
            },
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res_200 = await fetch_gpw_espi(client, "https://www.gpw.pl/komunikaty")
            assert res_200.not_modified is False
            assert len(res_200.items) == 3
            assert res_200.ingested_at == datetime(
                2026, 12, 19, 21, 15, tzinfo=timezone.utc
            )

            res_304 = await fetch_gpw_espi(
                client,
                "https://www.gpw.pl/komunikaty",
                etag='"gpw1"',
                last_modified="Sat, 19 Dec 2026 21:00:00 GMT",
            )
            assert res_304.not_modified is True
            assert res_304.items == []

    asyncio.run(_run())
