"""Async PostgreSQL data access layer for the stock news poller."""

from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from extractor import InstrumentRecord, TickerMatch

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceRecord:
    """Active feed or scraper source loaded from poller.sources."""

    id: int
    name: str
    source_type: str
    url_or_handle: str
    etag: str | None
    last_modified: str | None
    is_active: bool
    last_polled_at: datetime | None


@dataclass(frozen=True)
class InstrumentUpsertRow:
    """Normalized instrument mapping row ready for upsert into poller.instrument_map."""

    isin: str
    bossa_name: str | None
    gpw_ticker: str | None
    company_name: str | None
    market: str | None
    source: str


class PollerDB:
    """Thin async repository wrapping psycopg_pool.AsyncConnectionPool."""

    def __init__(
        self,
        dsn: str,
        min_size: int = 1,
        max_size: int = 4,
        pool: AsyncConnectionPool | None = None,
    ) -> None:
        self._dsn = dsn
        self._pool = pool or AsyncConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"row_factory": dict_row},
        )

    async def open(self) -> None:
        """Open the underlying async connection pool."""
        await self._pool.open()
        logger.info("Opened PostgreSQL AsyncConnectionPool.")

    async def close(self) -> None:
        """Close the underlying async connection pool cleanly."""
        await self._pool.close()
        logger.info("Closed PostgreSQL AsyncConnectionPool.")

    async def __aenter__(self) -> "PollerDB":
        await self.open()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def get_active_sources(
        self, source_type: str | None = "rss"
    ) -> list[SourceRecord]:
        """Fetch active sources, optionally filtered by source_type."""
        if source_type is None:
            query = """
                SELECT id, name, source_type, url_or_handle, etag,
                       last_modified, is_active, last_polled_at
                FROM poller.sources
                WHERE is_active = TRUE
                ORDER BY id ASC
            """
            params: tuple[Any, ...] = ()
        else:
            query = """
                SELECT id, name, source_type, url_or_handle, etag,
                       last_modified, is_active, last_polled_at
                FROM poller.sources
                WHERE is_active = TRUE AND source_type = %s
                ORDER BY id ASC
            """
            params = (source_type,)

        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, params)
                rows = await cur.fetchall()

        return [
            SourceRecord(
                id=row["id"],
                name=row["name"],
                source_type=row["source_type"],
                url_or_handle=row["url_or_handle"],
                etag=row["etag"],
                last_modified=row["last_modified"],
                is_active=row["is_active"],
                last_polled_at=row["last_polled_at"],
            )
            for row in rows
        ]

    async def get_instrument_map(self) -> list[InstrumentRecord]:
        """Load active ISIN/BOSSA/GPW instrument mappings from poller.instrument_map."""
        query = """
            SELECT isin, bossa_name, gpw_ticker, company_name, market
            FROM poller.instrument_map
            WHERE is_active = TRUE
            ORDER BY isin ASC
        """
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query)
                rows = await cur.fetchall()

        return [
            InstrumentRecord(
                isin=row["isin"].strip(),
                bossa_name=row["bossa_name"],
                gpw_ticker=row["gpw_ticker"],
                company_name=row["company_name"],
                market=row["market"],
            )
            for row in rows
        ]

    async def update_source_headers(
        self,
        source_id: int,
        etag: str | None,
        last_modified: str | None,
    ) -> None:
        """Persist HTTP conditional headers and bump last_polled_at for a source."""
        query = """
            UPDATE poller.sources
            SET etag = COALESCE(%s, etag),
                last_modified = COALESCE(%s, last_modified),
                last_polled_at = NOW()
            WHERE id = %s
        """
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (etag, last_modified, source_id))
            await conn.commit()

    async def insert_news_item(
        self,
        source_id: int,
        item_hash: str,
        external_id: str | None,
        title: str,
        body_text: str | None,
        url: str | None,
        published_at: datetime | None,
        ingested_at: datetime,
        language: str = "pl",
        raw_payload: dict[str, Any] | None = None,
        action_tag: str | None = None,
    ) -> int | None:
        """Insert a news item idempotently; returns the new id or None on duplicate."""
        query = """
            INSERT INTO poller.news_items (
                item_hash,
                source_id,
                external_id,
                title,
                body_text,
                url,
                published_at,
                ingested_at,
                language,
                action_tag,
                raw_payload
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (item_hash) DO NOTHING
            RETURNING id
        """
        payload_param = Jsonb(raw_payload) if raw_payload is not None else None
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    query,
                    (
                        item_hash,
                        source_id,
                        external_id,
                        title,
                        body_text,
                        url,
                        published_at,
                        ingested_at,
                        language,
                        action_tag,
                        payload_param,
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()

        return int(row["id"]) if row is not None else None

    async def insert_news_tickers(
        self,
        news_id: int,
        matches: list[TickerMatch],
    ) -> int:
        """Insert extracted ticker/ISIN links for a news item; returns inserted count."""
        if not matches:
            return 0

        # Resolve the ISIN FK against poller.instrument_map so unmapped ISINs
        # never trigger a foreign-key violation before instrument_map is synced.
        query = """
            INSERT INTO poller.news_tickers (
                news_id,
                ticker,
                isin,
                id_type,
                match_method,
                confidence
            ) VALUES (
                %s,
                %s,
                (SELECT im.isin FROM poller.instrument_map im WHERE im.isin = %s),
                %s,
                %s,
                %s
            )
            ON CONFLICT (news_id, ticker) DO NOTHING
        """
        params_seq = [
            (
                news_id,
                match.ticker,
                match.isin,
                match.id_type,
                match.match_method,
                match.confidence,
            )
            for match in matches
        ]
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(query, params_seq)
                inserted = (
                    cur.rowcount
                    if cur.rowcount is not None and cur.rowcount >= 0
                    else len(params_seq)
                )
            await conn.commit()

        return inserted

    async def log_alert(
        self,
        news_id: int,
        chat_id: str,
        thread_id: int | str | None,
        msg_id: int | None,
    ) -> int:
        """Record a sent Telegram alert in poller.alerts and return its id."""
        query = """
            INSERT INTO poller.alerts (
                news_id,
                telegram_chat_id,
                telegram_thread_id,
                telegram_msg_id
            ) VALUES (%s, %s, %s, %s)
            RETURNING id
        """
        thread_str = str(thread_id) if thread_id is not None else None
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (news_id, str(chat_id), thread_str, msg_id))
                row = await cur.fetchone()
            await conn.commit()

        return int(row["id"])

    async def upsert_instrument_map(
        self,
        rows: list[InstrumentUpsertRow],
    ) -> int:
        """Upsert ISIN <-> BOSSA <-> GPW instrument mappings preserving non-null fields."""
        if not rows:
            return 0

        query = """
            INSERT INTO poller.instrument_map (
                isin,
                bossa_name,
                gpw_ticker,
                company_name,
                market,
                source,
                is_active,
                updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, TRUE, NOW()
            )
            ON CONFLICT (isin) DO UPDATE SET
                bossa_name = COALESCE(EXCLUDED.bossa_name, poller.instrument_map.bossa_name),
                gpw_ticker = COALESCE(EXCLUDED.gpw_ticker, poller.instrument_map.gpw_ticker),
                company_name = COALESCE(EXCLUDED.company_name, poller.instrument_map.company_name),
                market = COALESCE(EXCLUDED.market, poller.instrument_map.market),
                source = COALESCE(EXCLUDED.source, poller.instrument_map.source),
                is_active = TRUE,
                updated_at = NOW()
        """
        params_seq = [
            (
                row.isin.strip().upper(),
                row.bossa_name,
                row.gpw_ticker,
                row.company_name,
                row.market,
                row.source,
            )
            for row in rows
        ]
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(query, params_seq)
            await conn.commit()

        return len(params_seq)
