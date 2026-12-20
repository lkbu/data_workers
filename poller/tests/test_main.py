"""Unit tests for poller/main.py."""

import asyncio
from datetime import datetime, timezone
import signal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from config import PollerConfig
from db import PollerDB, SourceRecord
from extractor import InstrumentRecord, TickerExtractor
import main as poller_main
from notifier import TelegramNotifier
from rss_fetcher import FetchedNewsItem, FetchResult


def _make_config() -> PollerConfig:
    return PollerConfig(
        database_url="postgresql://u:p@localhost:5432/db",
        telegram_bot_token="bot-token",
        telegram_chat_id="-100500",
        telegram_thread_id=12,
        poll_interval_seconds=5,
        request_timeout_seconds=5.0,
        max_concurrent_feeds=4,
    )


def _make_source(
    source_id: int = 1,
    source_type: str = "rss",
    last_polled_at: datetime | None = datetime(
        2026, 12, 19, 10, 0, tzinfo=timezone.utc
    ),
) -> SourceRecord:
    return SourceRecord(
        id=source_id,
        name=f"Source {source_id}",
        source_type=source_type,
        url_or_handle=f"https://example.com/feed/{source_id}",
        etag=None,
        last_modified=None,
        is_active=True,
        last_polled_at=last_polled_at,
    )


def _make_mock_db() -> MagicMock:
    db = MagicMock(spec=PollerDB)
    db.__aenter__ = AsyncMock(return_value=db)
    db.__aexit__ = AsyncMock(return_value=None)
    db.get_active_sources = AsyncMock(return_value=[])
    db.get_instrument_map = AsyncMock(
        return_value=[
            InstrumentRecord(
                isin="PLOPTTC00011", gpw_ticker="CDR", bossa_name="CDPROJEKT"
            )
        ]
    )
    db.update_source_headers = AsyncMock()
    db.insert_news_item = AsyncMock(return_value=101)
    db.insert_news_tickers = AsyncMock(return_value=1)
    db.log_alert = AsyncMock(return_value=1)
    return db


def test_poll_single_source_inserts_tags_and_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
    fetched_items = [
        FetchedNewsItem(
            external_id="dup-1",
            title="Duplicate CDR item",
            body_text=None,
            url="https://example.com/dup",
            published_at=now,
            language="pl",
            raw_payload={},
        ),
        FetchedNewsItem(
            external_id="new-1",
            title="CD Projekt (PLOPTTC00011) results",
            body_text="Strong sales",
            url="https://example.com/new",
            published_at=now,
            language="pl",
            raw_payload={},
        ),
    ]

    async def fake_fetcher(
        _client: httpx.AsyncClient,
        _url: str,
        _etag: str | None,
        _lm: str | None,
        _timeout: float,
    ) -> FetchResult:
        return FetchResult(
            not_modified=False,
            etag='"e1"',
            last_modified="lm1",
            ingested_at=now,
            items=fetched_items,
        )

    monkeypatch.setitem(poller_main.FETCHER_REGISTRY, "rss", fake_fetcher)

    db = _make_mock_db()
    db.insert_news_item = AsyncMock(side_effect=[None, 501])
    notifier = MagicMock(spec=TelegramNotifier)
    notifier.is_configured.return_value = True
    notifier.chat_id = "-100500"
    notifier.thread_id = 12
    notifier.send_alert = AsyncMock(return_value=999)

    extractor = TickerExtractor(
        watchlist_patterns={"CDR": [r"\bCDR\b", r"CD\s*Projekt"]},
        instrument_map=[InstrumentRecord(isin="PLOPTTC00011", gpw_ticker="CDR")],
    )

    async def _run() -> poller_main.PollCycleStats:
        async with httpx.AsyncClient() as client:
            return await poller_main.poll_single_source(
                source=_make_source(),
                client=client,
                db=db,
                extractor=extractor,
                notifier=notifier,
                semaphore=asyncio.Semaphore(2),
                request_timeout=5.0,
                seed_mode=False,
            )

    stats = asyncio.run(_run())
    assert stats.items_inserted == 1
    assert stats.items_duplicate == 1
    assert stats.alerts_sent == 1
    db.update_source_headers.assert_awaited_once_with(1, '"e1"', "lm1")
    db.insert_news_tickers.assert_awaited_once()
    db.log_alert.assert_awaited_once_with(
        news_id=501, chat_id="-100500", thread_id=12, msg_id=999
    )


@pytest.mark.parametrize(
    "seed_mode, last_polled_at",
    [
        (True, datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)),
        (False, None),
    ],
)
def test_poll_single_source_silent_on_seed_or_first_poll(
    seed_mode: bool,
    last_polled_at: datetime | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)

    async def fake_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            not_modified=False,
            etag=None,
            last_modified=None,
            ingested_at=now,
            items=[
                FetchedNewsItem(
                    external_id="id-1",
                    title="CDR headline",
                    body_text=None,
                    url="https://example.com/1",
                    published_at=now,
                    language="pl",
                    raw_payload={},
                )
            ],
        )

    monkeypatch.setitem(poller_main.FETCHER_REGISTRY, "rss", fake_fetcher)
    db = _make_mock_db()
    notifier = MagicMock(spec=TelegramNotifier)
    notifier.is_configured.return_value = True
    notifier.send_alert = AsyncMock(return_value=1)
    extractor = TickerExtractor(watchlist_patterns={"CDR": [r"\bCDR\b"]})

    async def _run() -> poller_main.PollCycleStats:
        async with httpx.AsyncClient() as client:
            return await poller_main.poll_single_source(
                source=_make_source(last_polled_at=last_polled_at),
                client=client,
                db=db,
                extractor=extractor,
                notifier=notifier,
                semaphore=asyncio.Semaphore(2),
                request_timeout=5.0,
                seed_mode=seed_mode,
            )

    stats = asyncio.run(_run())
    assert stats.items_inserted == 1
    assert stats.alerts_sent == 0
    notifier.send_alert.assert_not_awaited()


def test_poll_single_source_not_modified_unsupported_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)

    async def not_modified_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            not_modified=True,
            etag='"v1"',
            last_modified=None,
            ingested_at=now,
            items=[],
        )

    async def http_error_fetcher(*_args: Any) -> FetchResult:
        raise httpx.ConnectError("offline")

    async def boom_fetcher(*_args: Any) -> FetchResult:
        raise RuntimeError("unexpected")

    db = _make_mock_db()
    notifier = MagicMock(spec=TelegramNotifier)
    extractor = TickerExtractor()

    async def _run() -> None:
        async with httpx.AsyncClient() as client:
            # Unsupported source_type
            s_unsup = await poller_main.poll_single_source(
                _make_source(source_type="x"),
                client,
                db,
                extractor,
                notifier,
                asyncio.Semaphore(2),
                5.0,
                False,
            )
            assert s_unsup.sources_polled == 0

            # 304 Not Modified
            monkeypatch.setitem(
                poller_main.FETCHER_REGISTRY, "rss", not_modified_fetcher
            )
            s_304 = await poller_main.poll_single_source(
                _make_source(),
                client,
                db,
                extractor,
                notifier,
                asyncio.Semaphore(2),
                5.0,
                False,
            )
            assert s_304.not_modified_sources == 1

            # HTTP error
            monkeypatch.setitem(poller_main.FETCHER_REGISTRY, "rss", http_error_fetcher)
            s_http = await poller_main.poll_single_source(
                _make_source(),
                client,
                db,
                extractor,
                notifier,
                asyncio.Semaphore(2),
                5.0,
                False,
            )
            assert s_http.failed_sources == 1

            # Unexpected error
            monkeypatch.setitem(poller_main.FETCHER_REGISTRY, "rss", boom_fetcher)
            s_err = await poller_main.poll_single_source(
                _make_source(),
                client,
                db,
                extractor,
                notifier,
                asyncio.Semaphore(2),
                5.0,
                False,
            )
            assert s_err.failed_sources == 1

    asyncio.run(_run())


def test_poll_single_source_does_not_update_headers_on_insert_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)

    async def fake_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            not_modified=False,
            etag='"new-etag"',
            last_modified="Sat, 19 Dec 2026 20:00:00 GMT",
            ingested_at=now,
            items=[
                FetchedNewsItem(
                    external_id="id-1",
                    title="CDR headline",
                    body_text=None,
                    url="https://example.com/1",
                    published_at=now,
                    language="pl",
                    raw_payload={},
                )
            ],
        )

    monkeypatch.setitem(poller_main.FETCHER_REGISTRY, "rss", fake_fetcher)
    db = _make_mock_db()
    db.insert_news_item = AsyncMock(side_effect=RuntimeError("db down"))
    notifier = MagicMock(spec=TelegramNotifier)
    extractor = TickerExtractor()

    async def _run() -> poller_main.PollCycleStats:
        async with httpx.AsyncClient() as client:
            return await poller_main.poll_single_source(
                _make_source(),
                client,
                db,
                extractor,
                notifier,
                asyncio.Semaphore(2),
                5.0,
                False,
            )

    stats = asyncio.run(_run())
    assert stats.failed_sources == 1
    db.update_source_headers.assert_not_awaited()


def test_run_poll_cycle_and_service_lifecycle_and_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _make_mock_db()
    cfg = _make_config()

    # Empty sources cycle
    stats_empty = asyncio.run(
        poller_main.run_poller_service(cfg, seed_mode=True, db=db)
    )
    assert stats_empty.sources_polled == 0

    # Non-empty sources cycle via run_poll_cycle
    now = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)

    async def quick_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            not_modified=True, etag=None, last_modified=None, ingested_at=now, items=[]
        )

    monkeypatch.setitem(poller_main.FETCHER_REGISTRY, "rss", quick_fetcher)
    db.get_active_sources = AsyncMock(return_value=[_make_source(1), _make_source(2)])
    stats_non_empty = asyncio.run(
        poller_main.run_poller_service(cfg, run_once=True, db=db)
    )
    assert stats_non_empty.sources_polled == 2
    assert stats_non_empty.not_modified_sources == 2

    # Continuous loop exits cleanly when stop_event is set during wait
    stop_event = asyncio.Event()
    calls = 0

    async def fake_cycle(*_args: Any, **_kwargs: Any) -> poller_main.PollCycleStats:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient db error")
        return poller_main.PollCycleStats(sources_polled=1)

    async def fake_wait(evt: asyncio.Event, _interval: int) -> None:
        if calls >= 2:
            evt.set()

    monkeypatch.setattr(poller_main, "run_poll_cycle", fake_cycle)
    monkeypatch.setattr(poller_main, "wait_for_next_cycle", fake_wait)

    stats_loop = asyncio.run(
        poller_main.run_poller_service(
            cfg, seed_mode=False, db=db, stop_event=stop_event
        )
    )
    assert calls == 2
    assert stats_loop.sources_polled == 1


def test_wait_for_next_cycle_and_signal_registration_and_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run_wait() -> None:
        evt = asyncio.Event()
        await poller_main.wait_for_next_cycle(evt, 0)
        evt.set()
        await poller_main.wait_for_next_cycle(evt, 5)

        fake_loop = MagicMock(spec=asyncio.AbstractEventLoop)
        fake_loop.add_signal_handler.side_effect = NotImplementedError
        fake_loop.call_soon_threadsafe.side_effect = lambda fn, *a: fn(*a)
        registered: list[Any] = []

        def fake_signal(sig: Any, handler: Any) -> None:
            registered.append((sig, handler))

        monkeypatch.setattr(signal, "signal", fake_signal)
        stop_evt = asyncio.Event()
        poller_main.register_shutdown_handlers(fake_loop, stop_evt)
        assert len(registered) == 2
        registered[0][1](signal.SIGINT, None)
        assert stop_evt.is_set()

    asyncio.run(_run_wait())

    # CLI main() wiring
    cfg = _make_config()
    monkeypatch.setattr(poller_main, "load_config", lambda: cfg)
    monkeypatch.setattr(poller_main, "configure_logging", lambda _lvl: None)
    run_mock = AsyncMock(return_value=poller_main.PollCycleStats())
    monkeypatch.setattr(poller_main, "run_poller_service", run_mock)

    assert poller_main.main(["--seed"]) == 0
    assert poller_main.main(["--once"]) == 0
    assert run_mock.await_count == 2
