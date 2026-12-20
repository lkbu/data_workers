"""Unit tests for poller/keyword_poller.py."""

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from config import PollerConfig
from db import PollerDB, SourceRecord
from extractor import InstrumentRecord, TickerExtractor
import keyword_poller
from keyword_poller import (
    KeywordPollStats,
    KeywordRuleMatcher,
    RuleMatch,
    load_keyword_rules,
    poll_filtered_source,
    run_keyword_poller,
)
from notifier import TelegramNotifier
from rss_fetcher import FetchedNewsItem, FetchResult


def _make_config() -> PollerConfig:
    return PollerConfig(
        database_url="postgresql://u:p@localhost:5432/db",
        telegram_bot_token="bot-token",
        telegram_chat_id="-100500",
        telegram_thread_id=7,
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
                isin="PLOPTTC00011",
                gpw_ticker="CDR",
                bossa_name="CDPROJEKT",
                company_name="CDPROJEKT",
            )
        ]
    )
    db.update_source_headers = AsyncMock()
    db.insert_news_item = AsyncMock(return_value=101)
    db.insert_news_tickers = AsyncMock(return_value=1)
    db.log_alert = AsyncMock(return_value=1)
    return db


@pytest.mark.parametrize(
    "text, expected_action, expected_keywords",
    [
        ("", None, []),
        ("   ", None, []),
        ("Spółka ogłosiła wyniki, ale bez zmian.", None, []),
        (
            "CDPROJEKT publikuje raport (PLOPTTC00011).",
            "alert_immediate",
            ["PLOPTTC00011", "CDPROJEKT"],
        ),
        ("Zaliczka na dywidendę za 2026 r.", "dividend_watch", ["dywidend"]),
        ("CDR ogłasza wypłatę dywidendy.", "alert_immediate", ["CDR", "dywidend"]),
        ("Spółka ogłasza skup akcji własnych.", "buyback_watch", ["skup akcji"]),
    ],
)
def test_keyword_rule_matcher_matching_and_priority(
    text: str,
    expected_action: str | None,
    expected_keywords: list[str],
) -> None:
    matcher = KeywordRuleMatcher(
        rules={
            " ": "ignored",
            "CDR": "alert_immediate",
            "ALE": "llm_queue",
            "dywidend": "dividend_watch",
            "skup akcji": "buyback_watch",
        },
        instrument_map=[
            InstrumentRecord(
                isin="PLOPTTC00011", gpw_ticker="CDR", company_name="CDPROJEKT"
            ),
        ],
    )

    action, hits = matcher.find_matches(text)
    assert action == expected_action
    assert [h.keyword for h in hits] == expected_keywords


def test_load_keyword_rules_from_file_and_cli(tmp_path: Path) -> None:
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps({"CDR": "db_only"}), encoding="utf-8")

    loaded = load_keyword_rules(
        rules_file=rules_path,
        cli_rules=["CDR=alert_immediate", "dywidend=dividend_watch"],
    )
    assert loaded == {"CDR": "alert_immediate", "dywidend": "dividend_watch"}

    # Default rules when no file provided
    defaults = load_keyword_rules(rules_file=None, cli_rules=[])
    assert "CDR" in defaults

    # Invalid JSON structure
    bad_json = tmp_path / "bad.json"
    bad_json.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_keyword_rules(rules_file=bad_json)

    # Invalid --rule syntax
    with pytest.raises(ValueError, match="expected 'keyword=action'"):
        load_keyword_rules(cli_rules=["missing_equals"])


def test_poll_filtered_source_filters_saves_tags_and_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    fetched_items = [
        FetchedNewsItem(
            external_id="skip-1",
            title="Unrelated macro news",
            body_text="Nothing matching",
            url="https://example.com/skip",
            published_at=now,
            language="pl",
            raw_payload={},
        ),
        FetchedNewsItem(
            external_id="dup-1",
            title="CDR duplicate",
            body_text=None,
            url="https://example.com/dup",
            published_at=now,
            language="pl",
            raw_payload={},
        ),
        FetchedNewsItem(
            external_id="match-alert",
            title="CD Projekt (PLOPTTC00011) skup akcji",
            body_text="Program skupu",
            url="https://example.com/alert",
            published_at=now,
            language="pl",
            raw_payload={"origin": "gpw"},
        ),
        FetchedNewsItem(
            external_id="match-silent",
            title="Zaliczka na dywidendę",
            body_text="Brak alertu Telegram",
            url="https://example.com/div",
            published_at=now,
            language="pl",
            raw_payload={},
        ),
    ]

    async def fake_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            not_modified=False,
            etag='"v1"',
            last_modified="Sun, 20 Dec 2026 12:00:00 GMT",
            ingested_at=now,
            items=fetched_items,
        )

    monkeypatch.setitem(keyword_poller.FETCHER_REGISTRY, "rss", fake_fetcher)
    db = _make_mock_db()
    db.insert_news_item = AsyncMock(side_effect=[None, 501, 502])

    notifier = MagicMock(spec=TelegramNotifier)
    notifier.is_configured.return_value = True
    notifier.chat_id = "-100500"
    notifier.thread_id = 7
    notifier.send_alert = AsyncMock(return_value=888)

    instruments = [
        InstrumentRecord(
            isin="PLOPTTC00011", gpw_ticker="CDR", company_name="CDPROJEKT"
        )
    ]
    matcher = KeywordRuleMatcher(
        {"CDR": "alert_immediate", "dywidend": "dividend_watch"},
        instrument_map=instruments,
    )
    extractor = TickerExtractor(
        watchlist_patterns={"CDR": [r"\bCDR\b", r"CD\s*Projekt"]},
        instrument_map=instruments,
    )

    async def _run() -> KeywordPollStats:
        async with httpx.AsyncClient() as client:
            return await poll_filtered_source(
                source=_make_source(),
                client=client,
                matcher=matcher,
                extractor=extractor,
                db=db,
                notifier=notifier,
                semaphore=asyncio.Semaphore(2),
                request_timeout=5.0,
                seed_mode=False,
                dry_run=False,
            )

    stats = asyncio.run(_run())
    assert stats.items_matched == 3
    assert stats.items_saved == 2
    assert stats.items_skipped == 1
    assert stats.alerts_sent == 1

    # Verify action_tag and raw_payload['action'] were passed to insert_news_item
    alert_call = db.insert_news_item.call_args_list[1].kwargs
    assert alert_call["action_tag"] == "alert_immediate"
    assert alert_call["raw_payload"]["action"] == "alert_immediate"
    assert alert_call["raw_payload"]["origin"] == "gpw"

    div_call = db.insert_news_item.call_args_list[2].kwargs
    assert div_call["action_tag"] == "dividend_watch"

    # Only alert_immediate triggered Telegram (dividend_watch is DB-only)
    notifier.send_alert.assert_awaited_once()
    db.log_alert.assert_awaited_once_with(
        news_id=501, chat_id="-100500", thread_id=7, msg_id=888
    )
    db.update_source_headers.assert_awaited_once_with(
        1, '"v1"', "Sun, 20 Dec 2026 12:00:00 GMT"
    )


def test_poll_filtered_source_errors_not_modified_and_no_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    matcher = KeywordRuleMatcher({"CDR": "alert_immediate"})
    extractor = TickerExtractor()
    db = _make_mock_db()

    async def not_modified_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(True, '"e1"', None, now, [])

    async def http_err_fetcher(*_args: Any) -> FetchResult:
        raise httpx.ConnectError("offline")

    async def unexpected_err_fetcher(*_args: Any) -> FetchResult:
        raise RuntimeError("boom")

    async def one_item_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            False,
            '"e2"',
            None,
            now,
            [FetchedNewsItem("x1", "CDR news", None, "https://ex.com", now, "pl", {})],
        )

    async def _run() -> None:
        async with httpx.AsyncClient() as client:
            # Unsupported source type
            s_unsup = await poll_filtered_source(
                _make_source(source_type="x"),
                client,
                matcher,
                extractor,
                db,
                None,
                asyncio.Semaphore(2),
                5.0,
                False,
                False,
            )
            assert s_unsup.sources_polled == 0

            # HTTP 304
            monkeypatch.setitem(
                keyword_poller.FETCHER_REGISTRY, "rss", not_modified_fetcher
            )
            s_304 = await poll_filtered_source(
                _make_source(),
                client,
                matcher,
                extractor,
                db,
                None,
                asyncio.Semaphore(2),
                5.0,
                False,
                False,
            )
            assert s_304.not_modified_sources == 1

            # HTTP error
            monkeypatch.setitem(
                keyword_poller.FETCHER_REGISTRY, "rss", http_err_fetcher
            )
            s_http = await poll_filtered_source(
                _make_source(),
                client,
                matcher,
                extractor,
                db,
                None,
                asyncio.Semaphore(2),
                5.0,
                False,
                False,
            )
            assert s_http.failed_sources == 1

            # Unexpected fetch error
            monkeypatch.setitem(
                keyword_poller.FETCHER_REGISTRY, "rss", unexpected_err_fetcher
            )
            s_err = await poll_filtered_source(
                _make_source(),
                client,
                matcher,
                extractor,
                db,
                None,
                asyncio.Semaphore(2),
                5.0,
                False,
                False,
            )
            assert s_err.failed_sources == 1

            # Persistence failure must NOT update headers
            monkeypatch.setitem(
                keyword_poller.FETCHER_REGISTRY, "rss", one_item_fetcher
            )
            db.update_source_headers.reset_mock()
            db.insert_news_item = AsyncMock(side_effect=RuntimeError("db write fail"))
            s_db_err = await poll_filtered_source(
                _make_source(),
                client,
                matcher,
                extractor,
                db,
                None,
                asyncio.Semaphore(2),
                5.0,
                False,
                False,
            )
            assert s_db_err.failed_sources == 1
            db.update_source_headers.assert_not_awaited()

            # Non-dry-run with db=None simply skips DB write cleanly
            s_no_db = await poll_filtered_source(
                _make_source(),
                client,
                matcher,
                extractor,
                None,
                None,
                asyncio.Semaphore(2),
                5.0,
                False,
                False,
            )
            assert s_no_db.items_matched == 1
            assert s_no_db.items_saved == 0

    asyncio.run(_run())


def test_run_keyword_poller_dry_run_continuous_and_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    async def fake_fetcher(*_args: Any) -> FetchResult:
        return FetchResult(
            False,
            None,
            None,
            now,
            [
                FetchedNewsItem(
                    "g1", "CDR news", "Body", "https://ex.com/1", now, "pl", {}
                )
            ],
        )

    monkeypatch.setitem(keyword_poller.FETCHER_REGISTRY, "rss", fake_fetcher)
    monkeypatch.setitem(keyword_poller.FETCHER_REGISTRY, "espi", fake_fetcher)

    # Dry-run without DB
    async def _run_dry() -> KeywordPollStats:
        async with httpx.AsyncClient() as client:
            return await run_keyword_poller(
                rules={"CDR": "alert_immediate"},
                dry_run=True,
                client=client,
                stop_event=asyncio.Event(),
            )

    dry_stats = asyncio.run(_run_dry())
    assert dry_stats.sources_polled == len(keyword_poller.DEFAULT_WSE_SOURCES)
    assert dry_stats.items_matched == len(keyword_poller.DEFAULT_WSE_SOURCES)

    # Continuous mode recovers from transient cycle error and exits on stop_event
    cfg = _make_config()
    db = _make_mock_db()
    calls = 0

    async def flaky_sources(*_args: Any, **_kwargs: Any) -> list[SourceRecord]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient db blip")
        return [_make_source()]

    db.get_active_sources = AsyncMock(side_effect=flaky_sources)
    stop_event = asyncio.Event()

    async def fake_wait(evt: asyncio.Event, _interval: int) -> None:
        if calls >= 2:
            evt.set()

    monkeypatch.setattr(keyword_poller, "wait_for_next_cycle", fake_wait)

    async def _run_loop() -> KeywordPollStats:
        async with httpx.AsyncClient() as client:
            return await run_keyword_poller(
                rules={"CDR": "alert_immediate"},
                config=cfg,
                dry_run=False,
                seed_mode=False,
                run_once=False,
                db=db,
                client=client,
                stop_event=stop_event,
            )

    loop_stats = asyncio.run(_run_loop())
    assert calls == 2
    assert loop_stats.items_saved == 1

    # Single --once raises on DB error instead of swallowing
    db.get_active_sources = AsyncMock(side_effect=RuntimeError("fatal"))
    with pytest.raises(RuntimeError, match="fatal"):
        asyncio.run(
            run_keyword_poller(
                rules={"CDR": "alert_immediate"},
                config=cfg,
                run_once=True,
                db=db,
                stop_event=asyncio.Event(),
            )
        )

    # CLI main() wiring
    monkeypatch.setattr(keyword_poller, "load_config", lambda: cfg)
    monkeypatch.setattr(keyword_poller, "configure_logging", lambda _lvl: None)
    run_mock = AsyncMock(return_value=KeywordPollStats())
    monkeypatch.setattr(keyword_poller, "run_keyword_poller", run_mock)

    assert keyword_poller.main(["--dry-run", "--rule", "CDR=alert_immediate"]) == 0
    assert keyword_poller.main(["--once"]) == 0
    assert run_mock.await_count == 2
    assert RuleMatch("CDR", "alert_immediate").action == "alert_immediate"
