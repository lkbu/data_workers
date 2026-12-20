"""Standalone async stock news poller service entrypoint."""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import signal
import sys
from typing import Sequence

import httpx

from config import PollerConfig, configure_logging, load_config
from db import PollerDB, SourceRecord
from extractor import TickerExtractor
from gpw_fetcher import fetch_gpw_espi
from notifier import TelegramNotifier, format_news_alert
from rss_fetcher import FetchResult, compute_item_hash, fetch_rss_feed

logger = logging.getLogger(__name__)

SourceFetcher = Callable[
    [httpx.AsyncClient, str, str | None, str | None, float],
    Awaitable[FetchResult],
]

FETCHER_REGISTRY: dict[str, SourceFetcher] = {
    "rss": fetch_rss_feed,
    "espi": fetch_gpw_espi,
}


@dataclass(frozen=True)
class PollCycleStats:
    """Aggregated counters produced by a single polling cycle."""

    sources_polled: int = 0
    not_modified_sources: int = 0
    failed_sources: int = 0
    items_inserted: int = 0
    items_duplicate: int = 0
    alerts_sent: int = 0


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the poller service."""
    parser = argparse.ArgumentParser(
        description="Lightweight async stock news and GPW ESPI/EBI poller."
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help=(
            "Run a single silent pass to ingest existing items into PostgreSQL "
            "without sending Telegram alerts."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single normal polling cycle (with alerts enabled) and exit.",
    )
    return parser


def resolve_source_fetcher(source_type: str) -> SourceFetcher | None:
    """Look up the async fetcher strategy for a given poller.sources.source_type."""
    return FETCHER_REGISTRY.get(source_type.strip().lower())


async def poll_single_source(
    source: SourceRecord,
    client: httpx.AsyncClient,
    db: PollerDB,
    extractor: TickerExtractor,
    notifier: TelegramNotifier,
    semaphore: asyncio.Semaphore,
    request_timeout: float,
    seed_mode: bool,
) -> PollCycleStats:
    """Fetch, persist, tag, and optionally alert on new items for one source."""
    fetcher = resolve_source_fetcher(source.source_type)
    if fetcher is None:
        logger.warning(
            "Skipping source id=%s (%s): unsupported source_type=%r",
            source.id,
            source.name,
            source.source_type,
        )
        return PollCycleStats()

    try:
        async with semaphore:
            result = await fetcher(
                client,
                source.url_or_handle,
                source.etag,
                source.last_modified,
                request_timeout,
            )
    except httpx.HTTPError as exc:
        logger.error(
            "HTTP error polling source id=%s (%s) [%s]: %s",
            source.id,
            source.name,
            source.url_or_handle,
            exc,
        )
        return PollCycleStats(sources_polled=1, failed_sources=1)
    except Exception as exc:
        logger.error(
            "Unexpected error polling source id=%s (%s): %s",
            source.id,
            source.name,
            exc,
            exc_info=True,
        )
        return PollCycleStats(sources_polled=1, failed_sources=1)

    if result.not_modified:
        await db.update_source_headers(source.id, result.etag, result.last_modified)
        return PollCycleStats(sources_polled=1, not_modified_sources=1)

    is_silent = seed_mode or source.last_polled_at is None
    inserted = 0
    duplicates = 0
    alerts_sent = 0

    try:
        for item in result.items:
            item_hash = compute_item_hash(source.source_type, item.external_id)
            news_id = await db.insert_news_item(
                source_id=source.id,
                item_hash=item_hash,
                external_id=item.external_id,
                title=item.title,
                body_text=item.body_text,
                url=item.url,
                published_at=item.published_at,
                ingested_at=result.ingested_at,
                language=item.language,
                raw_payload=item.raw_payload,
            )
            if news_id is None:
                duplicates += 1
                continue

            inserted += 1
            combined_text = (
                f"{item.title}\n{item.body_text}" if item.body_text else item.title
            )
            matches = extractor.extract_matches(combined_text)
            if matches:
                await db.insert_news_tickers(news_id, matches)

            if not is_silent and matches and notifier.is_configured():
                message = format_news_alert(
                    source_name=source.name,
                    title=item.title,
                    url=item.url,
                    matches=matches,
                    body_text=item.body_text,
                    published_at=item.published_at,
                )
                msg_id = await notifier.send_alert(message)
                if msg_id is not None and notifier.chat_id is not None:
                    await db.log_alert(
                        news_id=news_id,
                        chat_id=notifier.chat_id,
                        thread_id=notifier.thread_id,
                        msg_id=msg_id,
                    )
                    alerts_sent += 1
    except Exception as exc:
        logger.error(
            "Error persisting items for source id=%s (%s); keeping previous HTTP validators: %s",
            source.id,
            source.name,
            exc,
            exc_info=True,
        )
        return PollCycleStats(
            sources_polled=1,
            failed_sources=1,
            items_inserted=inserted,
            items_duplicate=duplicates,
            alerts_sent=alerts_sent,
        )

    await db.update_source_headers(source.id, result.etag, result.last_modified)

    logger.info(
        "Polled %s (%s): inserted=%d duplicate=%d alerts=%d%s",
        source.name,
        source.source_type,
        inserted,
        duplicates,
        alerts_sent,
        " [silent]" if is_silent else "",
    )
    return PollCycleStats(
        sources_polled=1,
        items_inserted=inserted,
        items_duplicate=duplicates,
        alerts_sent=alerts_sent,
    )


async def run_poll_cycle(
    config: PollerConfig,
    db: PollerDB,
    client: httpx.AsyncClient,
    extractor: TickerExtractor,
    notifier: TelegramNotifier,
    seed_mode: bool = False,
) -> PollCycleStats:
    """Execute one concurrent polling cycle across all active sources."""
    sources = await db.get_active_sources(source_type=None)
    if not sources:
        logger.warning(
            "No active sources found in poller.sources. Run sql/002_gpw_sources_seed.sql."
        )
        return PollCycleStats()

    semaphore = asyncio.Semaphore(config.max_concurrent_feeds)
    tasks = [
        poll_single_source(
            source=source,
            client=client,
            db=db,
            extractor=extractor,
            notifier=notifier,
            semaphore=semaphore,
            request_timeout=config.request_timeout_seconds,
            seed_mode=seed_mode,
        )
        for source in sources
    ]
    results = await asyncio.gather(*tasks)

    return PollCycleStats(
        sources_polled=sum(r.sources_polled for r in results),
        not_modified_sources=sum(r.not_modified_sources for r in results),
        failed_sources=sum(r.failed_sources for r in results),
        items_inserted=sum(r.items_inserted for r in results),
        items_duplicate=sum(r.items_duplicate for r in results),
        alerts_sent=sum(r.alerts_sent for r in results),
    )


def register_shutdown_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
) -> None:
    """Register SIGINT and SIGTERM handlers to trigger graceful async shutdown."""

    def handle_stop(signum: int | None = None, _frame: object = None) -> None:
        logger.info("Shutdown signal received (%s); finishing current cycle.", signum)
        loop.call_soon_threadsafe(stop_event.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, handle_stop, sig)
        except NotImplementedError, RuntimeError, ValueError:
            signal.signal(sig, handle_stop)


async def wait_for_next_cycle(stop_event: asyncio.Event, interval_seconds: int) -> None:
    """Sleep up to interval_seconds, waking immediately if stop_event is set."""
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
    except asyncio.TimeoutError:
        return


async def run_poller_service(
    config: PollerConfig,
    seed_mode: bool = False,
    run_once: bool = False,
    db: PollerDB | None = None,
    stop_event: asyncio.Event | None = None,
) -> PollCycleStats:
    """Manage DB pool, HTTP client, instrument map, and polling loop lifecycle."""
    active_stop_event = stop_event or asyncio.Event()
    if stop_event is None:
        register_shutdown_handlers(asyncio.get_running_loop(), active_stop_event)

    db_instance = db or PollerDB(dsn=config.database_url)
    last_stats = PollCycleStats()

    async with db_instance:
        instruments = await db_instance.get_instrument_map()
        logger.info(
            "Loaded %d active instruments from poller.instrument_map.", len(instruments)
        )
        extractor = TickerExtractor(
            watchlist_patterns=config.watchlist_patterns,
            instrument_map=instruments,
        )

        async with httpx.AsyncClient() as client:
            notifier = TelegramNotifier(
                client=client,
                bot_token=config.telegram_bot_token,
                chat_id=config.telegram_chat_id,
                thread_id=config.telegram_thread_id,
                timeout=config.request_timeout_seconds,
            )

            while not active_stop_event.is_set():
                try:
                    last_stats = await run_poll_cycle(
                        config=config,
                        db=db_instance,
                        client=client,
                        extractor=extractor,
                        notifier=notifier,
                        seed_mode=seed_mode,
                    )
                    logger.info(
                        "Cycle summary: polled=%d not_modified=%d failed=%d inserted=%d duplicate=%d alerts=%d",
                        last_stats.sources_polled,
                        last_stats.not_modified_sources,
                        last_stats.failed_sources,
                        last_stats.items_inserted,
                        last_stats.items_duplicate,
                        last_stats.alerts_sent,
                    )
                except Exception as exc:
                    if seed_mode or run_once:
                        raise
                    logger.error(
                        "Poll cycle failed unexpectedly; retrying after %ss: %s",
                        config.poll_interval_seconds,
                        exc,
                        exc_info=True,
                    )
                if seed_mode or run_once:
                    break
                await wait_for_next_cycle(
                    active_stop_event, config.poll_interval_seconds
                )

    logger.info("Poller service stopped cleanly.")
    return last_stats


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the standalone poller service."""
    args = build_arg_parser().parse_args(argv)
    config = load_config()
    configure_logging(config.log_level)

    mode = "seed" if args.seed else ("once" if args.once else "continuous")
    logger.info(
        "Starting stock news poller (mode=%s, interval=%ss, max_concurrent=%d).",
        mode,
        config.poll_interval_seconds,
        config.max_concurrent_feeds,
    )
    asyncio.run(
        run_poller_service(
            config=config,
            seed_mode=args.seed,
            run_once=args.once,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
