"""Unit tests for poller/db.py."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from db import InstrumentUpsertRow, PollerDB, SourceRecord
from extractor import InstrumentRecord, TickerMatch


class _FakeAsyncContext:
    def __init__(self, target: Any) -> None:
        self._target = target

    async def __aenter__(self) -> Any:
        return self._target

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _build_mock_pool(
    fetchall_rows: list[dict[str, Any]] | None = None,
    fetchone_row: dict[str, Any] | None = None,
    rowcount: int = 0,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.executemany = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=fetchall_rows or [])
    cursor.fetchone = AsyncMock(return_value=fetchone_row)
    cursor.rowcount = rowcount

    conn = MagicMock()
    conn.cursor = MagicMock(return_value=_FakeAsyncContext(cursor))
    conn.commit = AsyncMock()

    pool = MagicMock()
    pool.open = AsyncMock()
    pool.close = AsyncMock()
    pool.connection = MagicMock(return_value=_FakeAsyncContext(conn))
    return pool, conn, cursor


def test_poller_db_context_manager_and_queries() -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        source_rows = [
            {
                "id": 1,
                "name": "Bankier ESPI",
                "source_type": "rss",
                "url_or_handle": "https://www.bankier.pl/rss/espi.xml",
                "etag": '"abc"',
                "last_modified": "Sat, 19 Dec 2026 12:00:00 GMT",
                "is_active": True,
                "last_polled_at": now,
            }
        ]
        pool, conn, cursor = _build_mock_pool(fetchall_rows=source_rows)
        db = PollerDB(dsn="postgresql://u:p@localhost/db", pool=pool)

        async with db:
            rss_sources = await db.get_active_sources("rss")
            all_sources = await db.get_active_sources(None)

        pool.open.assert_awaited_once()
        pool.close.assert_awaited_once()
        assert rss_sources == [
            SourceRecord(
                id=1,
                name="Bankier ESPI",
                source_type="rss",
                url_or_handle="https://www.bankier.pl/rss/espi.xml",
                etag='"abc"',
                last_modified="Sat, 19 Dec 2026 12:00:00 GMT",
                is_active=True,
                last_polled_at=now,
            )
        ]
        assert len(all_sources) == 1
        assert cursor.execute.await_count == 2

    asyncio.run(_run())


def test_get_instrument_map_and_update_source_headers() -> None:
    async def _run() -> None:
        inst_rows = [
            {
                "isin": "PLOPTTC00011 ",
                "bossa_name": "CDPROJEKT",
                "gpw_ticker": "CDR",
                "company_name": "CD PROJEKT S.A.",
                "market": "GPW",
            }
        ]
        pool, conn, cursor = _build_mock_pool(fetchall_rows=inst_rows)
        db = PollerDB(dsn="postgresql://u:p@localhost/db", pool=pool)

        instruments = await db.get_instrument_map()
        assert instruments == [
            InstrumentRecord(
                isin="PLOPTTC00011",
                bossa_name="CDPROJEKT",
                gpw_ticker="CDR",
                company_name="CD PROJEKT S.A.",
                market="GPW",
            )
        ]

        await db.update_source_headers(1, '"etag1"', "Sat, 19 Dec 2026 12:00:00 GMT")
        conn.commit.assert_awaited_once()
        assert cursor.execute.await_count == 2

    asyncio.run(_run())


@pytest.mark.parametrize(
    "fetchone_row, expected_id",
    [
        ({"id": 42}, 42),
        (None, None),
    ],
)
def test_insert_news_item_new_and_duplicate(
    fetchone_row: dict[str, Any] | None, expected_id: int | None
) -> None:
    async def _run() -> None:
        pool, conn, cursor = _build_mock_pool(fetchone_row=fetchone_row)
        db = PollerDB(dsn="postgresql://u:p@localhost/db", pool=pool)

        ingested = datetime(2026, 12, 19, 12, 5, tzinfo=timezone.utc)
        news_id = await db.insert_news_item(
            source_id=1,
            item_hash="a" * 64,
            external_id="geru:123",
            title="CD Projekt results",
            body_text="Strong Q4",
            url="https://www.gpw.pl/komunikat?geru_id=123",
            published_at=ingested,
            ingested_at=ingested,
            raw_payload={"geru_id": "123"},
            action_tag="alert_immediate",
        )
        assert news_id == expected_id
        conn.commit.assert_awaited_once()
        assert "ON CONFLICT (item_hash) DO NOTHING" in cursor.execute.call_args[0][0]
        assert cursor.execute.call_args[0][1][9] == "alert_immediate"

    asyncio.run(_run())


def test_insert_news_tickers_and_log_alert_and_upsert_instruments() -> None:
    async def _run() -> None:
        pool, conn, cursor = _build_mock_pool(fetchone_row={"id": 99}, rowcount=2)
        db = PollerDB(dsn="postgresql://u:p@localhost/db", pool=pool)

        assert await db.insert_news_tickers(10, []) == 0
        matches = [
            TickerMatch(
                ticker="CDR",
                isin="PLOPTTC00011",
                id_type="isin",
                match_method="isin_regex",
                confidence=Decimal("1.00"),
            ),
            TickerMatch(
                ticker="PKO",
                isin=None,
                id_type="ticker",
                match_method="regex",
                confidence=Decimal("1.00"),
            ),
        ]
        inserted = await db.insert_news_tickers(10, matches)
        assert inserted == 2
        cursor.executemany.assert_awaited_once()

        alert_id = await db.log_alert(10, "-100123", 7, 555)
        assert alert_id == 99

        assert await db.upsert_instrument_map([]) == 0
        upserted = await db.upsert_instrument_map(
            [
                InstrumentUpsertRow(
                    isin="PLOPTTC00011",
                    bossa_name="CDPROJEKT",
                    gpw_ticker="CDR",
                    company_name="CDPROJEKT",
                    market="GPW",
                    source="bossa_eod",
                )
            ]
        )
        assert upserted == 1

    asyncio.run(_run())
