"""Keyword-filtered WSE/GPW news poller with rule-driven DB tagging and actions."""

import argparse
import asyncio
from dataclasses import dataclass
import html
import json
import logging
from pathlib import Path
import re
import sys
from typing import Sequence

import httpx

from config import PollerConfig, configure_logging, load_config
from db import PollerDB, SourceRecord
from extractor import InstrumentRecord, TickerExtractor
from gpw_fetcher import fetch_gpw_espi
from main import (
    SourceFetcher,
    register_shutdown_handlers,
    wait_for_next_cycle,
)
from notifier import TelegramNotifier, format_news_alert
from rss_fetcher import compute_item_hash, fetch_rss_feed

logger = logging.getLogger(__name__)

# Default keyword -> action/DB-tag rules.
# Keys:
#   - 3-char all-uppercase tickers (e.g. "CDR", "PKO") match uppercase whole words
#     and auto-expand to their ISIN + company_name from poller.instrument_map.
#   - 12-char ISINs (e.g. "PLOPTTC00011") match exact ISIN.
#   - General phrases or Polish stems (e.g. "CD Projekt", "dywidend", "skup akcji")
#     match case-insensitively with Polish diacritics support.
KEYWORD_RULES: dict[str, str] = {
    "CDR": "alert_immediate",
    "CD Projekt": "alert_immediate",
    "PLOPTTC00011": "alert_immediate",
    "PKO": "alert_immediate",
    "PKO Bank Polski": "alert_immediate",
    "ORLEN": "llm_queue",
    "Allegro": "llm_queue",
    "dywidend": "dividend_watch",
    "skup akcji": "buyback_watch",
    "wezwani": "alert_immediate",
}

# Action values that trigger an immediate Telegram alert (others save to DB silently).
TELEGRAM_ALERT_ACTIONS: frozenset[str] = frozenset({"alert_immediate", "buyback_watch"})

# Priority when multiple keywords match the same item (highest wins for action_tag).
ACTION_PRIORITY: dict[str, int] = {
    "alert_immediate": 100,
    "buyback_watch": 80,
    "dividend_watch": 60,
    "llm_queue": 40,
    "db_only": 10,
}

# Default live WSE sources used in --dry-run (when DB is not connected).
DEFAULT_WSE_SOURCES: tuple[SourceRecord, ...] = (
    SourceRecord(
        1,
        "GPW ESPI/EBI Komunikaty",
        "espi",
        "https://www.gpw.pl/komunikaty",
        None,
        None,
        True,
        None,
    ),
    SourceRecord(
        2,
        "Bankier.pl ESPI/EBI",
        "rss",
        "https://www.bankier.pl/rss/espi.xml",
        None,
        None,
        True,
        None,
    ),
    SourceRecord(
        3,
        "GPW Komunikaty Giełdowe",
        "rss",
        "https://www.gpw.pl/rss_komunikaty",
        None,
        None,
        True,
        None,
    ),
    SourceRecord(
        4,
        "Bankier.pl Giełda",
        "rss",
        "https://www.bankier.pl/rss/gielda.xml",
        None,
        None,
        True,
        None,
    ),
    SourceRecord(
        5,
        "Strefa Inwestorów",
        "rss",
        "https://strefainwestorow.pl/rss.xml",
        None,
        None,
        True,
        None,
    ),
)

FETCHER_REGISTRY: dict[str, SourceFetcher] = {
    "rss": fetch_rss_feed,
    "espi": fetch_gpw_espi,
}

_WORD_CHARS = "A-Za-z0-9ĄĆĘŁŃÓŚŹŻąćęłńóśźż"
_LEFT_BOUNDARY = rf"(?<![{_WORD_CHARS}])"
_RIGHT_BOUNDARY = rf"(?![{_WORD_CHARS}])"
_ISIN_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


@dataclass(frozen=True)
class RuleMatch:
    """One keyword rule match and its configured downstream action/tag."""

    keyword: str
    action: str


@dataclass(frozen=True)
class KeywordPollStats:
    """Aggregated counters produced by a keyword-filtered polling pass."""

    sources_polled: int = 0
    not_modified_sources: int = 0
    failed_sources: int = 0
    items_matched: int = 0
    items_saved: int = 0
    items_skipped: int = 0
    alerts_sent: int = 0


def compile_keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Compile a Polish-aware regex for a ticker, ISIN, or phrase/stem keyword."""
    escaped = re.escape(keyword)
    if len(keyword) == 3 and keyword.isupper() and keyword.isalnum():
        return re.compile(rf"{_LEFT_BOUNDARY}{escaped}{_RIGHT_BOUNDARY}")
    if _ISIN_PATTERN.match(keyword.upper()):
        return re.compile(rf"{_LEFT_BOUNDARY}{escaped}{_RIGHT_BOUNDARY}", re.IGNORECASE)
    return re.compile(rf"{_LEFT_BOUNDARY}{escaped}", re.IGNORECASE)


class KeywordRuleMatcher:
    """Compile keyword -> action rules and expand 3-letter GPW tickers via instrument_map."""

    def __init__(
        self,
        rules: dict[str, str],
        instrument_map: Sequence[InstrumentRecord] = (),
    ) -> None:
        self._compiled: list[tuple[str, str, re.Pattern[str]]] = []
        by_ticker = {
            rec.gpw_ticker.upper(): rec for rec in instrument_map if rec.gpw_ticker
        }

        for raw_kw, raw_action in rules.items():
            kw = raw_kw.strip()
            action = raw_action.strip()
            if not kw or not action:
                continue
            self._compiled.append((kw, action, compile_keyword_pattern(kw)))

            if len(kw) == 3 and kw.isupper() and kw in by_ticker:
                rec = by_ticker[kw]
                self._compiled.append(
                    (rec.isin, action, compile_keyword_pattern(rec.isin))
                )
                if rec.company_name:
                    self._compiled.append(
                        (
                            rec.company_name,
                            action,
                            compile_keyword_pattern(rec.company_name),
                        )
                    )

    def find_matches(self, text: str) -> tuple[str | None, list[RuleMatch]]:
        """Return (primary_action, all_matches) or (None, []) when no rule matches."""
        if not text or not text.strip():
            return (None, [])

        hits: list[RuleMatch] = []
        seen: set[tuple[str, str]] = set()
        for kw, action, pattern in self._compiled:
            if pattern.search(text) and (kw, action) not in seen:
                seen.add((kw, action))
                hits.append(RuleMatch(keyword=kw, action=action))

        if not hits:
            return (None, [])

        primary = max(hits, key=lambda h: ACTION_PRIORITY.get(h.action, 0)).action
        return (primary, hits)


def load_keyword_rules(
    rules_file: Path | None = None,
    cli_rules: Sequence[str] = (),
) -> dict[str, str]:
    """Load keyword -> action rules from a JSON file and/or --rule 'KEY=ACTION' flags."""
    if rules_file is not None:
        raw = json.loads(rules_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(
                "Rules file must be a JSON object mapping keyword -> action."
            )
        merged = {str(k).strip(): str(v).strip() for k, v in raw.items()}
    else:
        merged = dict(KEYWORD_RULES)

    for pair in cli_rules:
        if "=" not in pair:
            raise ValueError(f"Invalid --rule {pair!r}; expected 'keyword=action'.")
        key, value = pair.split("=", 1)
        merged[key.strip()] = value.strip()

    return merged


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for the keyword-filtered poller."""
    parser = argparse.ArgumentParser(
        description="Keyword-filtered WSE/GPW news poller with action tagging."
    )
    parser.add_argument(
        "--rules-file",
        type=Path,
        default=None,
        help="Path to a JSON object mapping 'keyword_to_look_for' -> 'action_option'.",
    )
    parser.add_argument(
        "--rule",
        action="append",
        default=[],
        help="Inline rule override 'keyword=action' (repeatable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch live WSE sources and log matched items without writing to PostgreSQL.",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Run a single silent pass saving matching items without Telegram alerts.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single polling pass with actions enabled and exit.",
    )
    return parser


async def poll_filtered_source(
    source: SourceRecord,
    client: httpx.AsyncClient,
    matcher: KeywordRuleMatcher,
    extractor: TickerExtractor,
    db: PollerDB | None,
    notifier: TelegramNotifier | None,
    semaphore: asyncio.Semaphore,
    request_timeout: float,
    seed_mode: bool,
    dry_run: bool,
) -> KeywordPollStats:
    """Fetch one source and persist/alert ONLY on items matching configured keywords."""
    fetcher = FETCHER_REGISTRY.get(source.source_type.strip().lower())
    if fetcher is None:
        logger.warning(
            "Skipping source id=%s (%s): unsupported source_type=%r",
            source.id,
            source.name,
            source.source_type,
        )
        return KeywordPollStats()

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
        return KeywordPollStats(sources_polled=1, failed_sources=1)
    except Exception as exc:
        logger.error(
            "Unexpected error polling source id=%s (%s): %s",
            source.id,
            source.name,
            exc,
            exc_info=True,
        )
        return KeywordPollStats(sources_polled=1, failed_sources=1)

    if result.not_modified:
        if db is not None and not dry_run:
            await db.update_source_headers(source.id, result.etag, result.last_modified)
        return KeywordPollStats(sources_polled=1, not_modified_sources=1)

    is_silent = seed_mode or source.last_polled_at is None
    matched = 0
    saved = 0
    skipped = 0
    alerts_sent = 0

    try:
        for item in result.items:
            combined = (
                f"{item.title}\n{item.body_text}" if item.body_text else item.title
            )
            primary_action, rule_hits = matcher.find_matches(combined)
            if primary_action is None:
                skipped += 1
                continue

            matched += 1
            enriched_payload = {
                **item.raw_payload,
                "action": primary_action,
                "matched_keywords": [
                    {"keyword": h.keyword, "action": h.action} for h in rule_hits
                ],
            }

            if dry_run:
                logger.info(
                    "[MATCH action=%s keywords=%s] (%s) %s",
                    primary_action,
                    [h.keyword for h in rule_hits],
                    source.name,
                    item.title,
                )
                continue

            if db is None:
                continue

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
                raw_payload=enriched_payload,
                action_tag=primary_action,
            )
            if news_id is None:
                continue

            saved += 1
            ticker_matches = extractor.extract_matches(combined)
            if ticker_matches:
                await db.insert_news_tickers(news_id, ticker_matches)

            if (
                not is_silent
                and primary_action in TELEGRAM_ALERT_ACTIONS
                and notifier is not None
                and notifier.is_configured()
            ):
                alert_text = (
                    f"🏷 <code>{html.escape(primary_action)}</code>\n"
                    + format_news_alert(
                        source_name=source.name,
                        title=item.title,
                        url=item.url,
                        matches=ticker_matches,
                        body_text=item.body_text,
                        published_at=item.published_at,
                    )
                )
                msg_id = await notifier.send_alert(alert_text)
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
            "Error persisting filtered items for source id=%s (%s); keeping previous validators: %s",
            source.id,
            source.name,
            exc,
            exc_info=True,
        )
        return KeywordPollStats(
            sources_polled=1,
            failed_sources=1,
            items_matched=matched,
            items_saved=saved,
            items_skipped=skipped,
            alerts_sent=alerts_sent,
        )

    if db is not None and not dry_run:
        await db.update_source_headers(source.id, result.etag, result.last_modified)

    logger.info(
        "Filtered %s (%s): matched=%d saved=%d skipped=%d alerts=%d",
        source.name,
        source.source_type,
        matched,
        saved,
        skipped,
        alerts_sent,
    )
    return KeywordPollStats(
        sources_polled=1,
        items_matched=matched,
        items_saved=saved,
        items_skipped=skipped,
        alerts_sent=alerts_sent,
    )


def aggregate_stats(results: Sequence[KeywordPollStats]) -> KeywordPollStats:
    """Sum per-source KeywordPollStats into a cycle summary."""
    return KeywordPollStats(
        sources_polled=sum(r.sources_polled for r in results),
        not_modified_sources=sum(r.not_modified_sources for r in results),
        failed_sources=sum(r.failed_sources for r in results),
        items_matched=sum(r.items_matched for r in results),
        items_saved=sum(r.items_saved for r in results),
        items_skipped=sum(r.items_skipped for r in results),
        alerts_sent=sum(r.alerts_sent for r in results),
    )


async def run_keyword_poller(
    rules: dict[str, str],
    config: PollerConfig | None = None,
    dry_run: bool = False,
    seed_mode: bool = False,
    run_once: bool = False,
    db: PollerDB | None = None,
    client: httpx.AsyncClient | None = None,
    stop_event: asyncio.Event | None = None,
) -> KeywordPollStats:
    """Run the keyword-filtered polling loop (or single --dry-run/--seed/--once pass)."""
    active_stop = stop_event or asyncio.Event()
    if stop_event is None:
        register_shutdown_handlers(asyncio.get_running_loop(), active_stop)

    if dry_run:
        matcher = KeywordRuleMatcher(rules)
        extractor = TickerExtractor()
        semaphore = asyncio.Semaphore(5)
        owns_client = client is None
        http_client = client or httpx.AsyncClient()
        try:
            results = await asyncio.gather(
                *(
                    poll_filtered_source(
                        source=src,
                        client=http_client,
                        matcher=matcher,
                        extractor=extractor,
                        db=None,
                        notifier=None,
                        semaphore=semaphore,
                        request_timeout=10.0,
                        seed_mode=True,
                        dry_run=True,
                    )
                    for src in DEFAULT_WSE_SOURCES
                )
            )
        finally:
            if owns_client:
                await http_client.aclose()
        summary = aggregate_stats(results)
        logger.info(
            "Dry-run summary: polled=%d matched=%d skipped=%d failed=%d",
            summary.sources_polled,
            summary.items_matched,
            summary.items_skipped,
            summary.failed_sources,
        )
        return summary

    active_config = config or load_config()
    db_instance = db or PollerDB(dsn=active_config.database_url)
    last_stats = KeywordPollStats()

    async with db_instance:
        instruments = await db_instance.get_instrument_map()
        matcher = KeywordRuleMatcher(rules, instrument_map=instruments)
        extractor = TickerExtractor(
            watchlist_patterns=active_config.watchlist_patterns,
            instrument_map=instruments,
        )

        owns_client = client is None
        http_client = client or httpx.AsyncClient()
        try:
            notifier = TelegramNotifier(
                client=http_client,
                bot_token=active_config.telegram_bot_token,
                chat_id=active_config.telegram_chat_id,
                thread_id=active_config.telegram_thread_id,
                timeout=active_config.request_timeout_seconds,
            )
            semaphore = asyncio.Semaphore(active_config.max_concurrent_feeds)

            while not active_stop.is_set():
                try:
                    sources = await db_instance.get_active_sources(source_type=None)
                    results = await asyncio.gather(
                        *(
                            poll_filtered_source(
                                source=src,
                                client=http_client,
                                matcher=matcher,
                                extractor=extractor,
                                db=db_instance,
                                notifier=notifier,
                                semaphore=semaphore,
                                request_timeout=active_config.request_timeout_seconds,
                                seed_mode=seed_mode,
                                dry_run=False,
                            )
                            for src in sources
                        )
                    )
                    last_stats = aggregate_stats(results)
                    logger.info(
                        "Cycle summary: polled=%d matched=%d saved=%d skipped=%d alerts=%d failed=%d",
                        last_stats.sources_polled,
                        last_stats.items_matched,
                        last_stats.items_saved,
                        last_stats.items_skipped,
                        last_stats.alerts_sent,
                        last_stats.failed_sources,
                    )
                except Exception as exc:
                    if seed_mode or run_once:
                        raise
                    logger.error(
                        "Keyword poll cycle failed; retrying after %ss: %s",
                        active_config.poll_interval_seconds,
                        exc,
                        exc_info=True,
                    )

                if seed_mode or run_once:
                    break
                await wait_for_next_cycle(
                    active_stop, active_config.poll_interval_seconds
                )
        finally:
            if owns_client:
                await http_client.aclose()

    return last_stats


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the keyword-filtered poller."""
    args = build_arg_parser().parse_args(argv)
    configure_logging("INFO")

    rules = load_keyword_rules(args.rules_file, args.rule)
    config: PollerConfig | None = None
    if not args.dry_run:
        config = load_config()
        configure_logging(config.log_level)

    logger.info("Starting keyword poller with %d rule(s).", len(rules))
    asyncio.run(
        run_keyword_poller(
            rules=rules,
            config=config,
            dry_run=args.dry_run,
            seed_mode=args.seed,
            run_once=args.once,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
