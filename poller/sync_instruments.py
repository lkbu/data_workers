"""Standalone script to populate and upsert poller.instrument_map (ISIN <-> BOSSA <-> GPW)."""

import argparse
import asyncio
import csv
from dataclasses import dataclass
from html.parser import HTMLParser
import logging
from pathlib import Path
import re
import sys
from typing import Any, Sequence

import httpx

from config import configure_logging, load_config
from db import InstrumentUpsertRow, PollerDB
from gpw_fetcher import GPW_BROWSER_HEADERS

logger = logging.getLogger(__name__)

GPW_MAIN_QUOTATIONS_URL = (
    "https://www.gpw.pl/ajaxindex.php"
    "?action=GPWQuotations&start=showTable&tab=all&lang=PL&type=&full=1&format=html"
)
NEWCONNECT_QUOTATIONS_URL = (
    "https://newconnect.pl/ajaxindex.php"
    "?action=NCExternalDataFrontController&start=showTable&type=ALL"
    "&system_type=&tab=all&lang=PL&full=1&format=html"
)
BOSSA_INSTRUMENT_URL_TEMPLATE = "https://bossa.pl/notowania/instrumenty/{ticker}"

_ISIN_PATTERN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_BOSSA_ISIN_FIELD_PATTERN = re.compile(
    r"label-title[^>]*>\s*ISIN\s*</div>\s*<div[^>]*label-value[^>]*>\s*([A-Z]{2}[A-Z0-9]{9}[0-9])\s*</div>",
    re.IGNORECASE | re.DOTALL,
)
_BOSSA_H1_PATTERN = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class BossaLocalEntry:
    """One row loaded from a local BOSSA CSV, TSV, LST, or Parquet file."""

    bossa_name: str
    isin: str | None = None
    gpw_ticker: str | None = None
    company_name: str | None = None
    market: str | None = None


@dataclass(frozen=True)
class SyncSummary:
    """Summary counts from a sync_instruments run."""

    gpw_fetched: int
    bossa_loaded: int
    matched: int
    unmatched: int
    upserted: int


class _HTMLTableParser(HTMLParser):
    """Extract table rows and cells from GPW / NewConnect HTML quotation tables."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._in_tr = False
        self._in_cell = False
        self._current_row: list[str] = []
        self._current_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower == "tr":
            self._in_tr = True
            self._current_row = []
        elif lower in ("td", "th") and self._in_tr:
            self._in_cell = True
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("td", "th") and self._in_cell:
            self._in_cell = False
            self._current_row.append(" ".join("".join(self._current_cell).split()))
        elif lower == "tr" and self._in_tr:
            self._in_tr = False
            if self._current_row:
                self.rows.append(self._current_row)

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._current_cell.append(data)


def normalize_lookup_key(value: str | None) -> str:
    """Normalize an instrument name or ticker to uppercase alphanumeric characters."""
    if not value:
        return ""
    return re.sub(r"[^A-Z0-9]", "", value.strip().upper())


def parse_gpw_quotations_html(
    html_text: str,
    market: str,
) -> list[InstrumentUpsertRow]:
    """Parse GPW Main Market or NewConnect quotation HTML tables into instrument rows."""
    parser = _HTMLTableParser()
    parser.feed(html_text)
    parser.close()

    name_idx: int | None = None
    isin_idx: int | None = None
    ticker_idx: int | None = None

    for row in parser.rows[:5]:
        normalized = [cell.strip().lower() for cell in row]
        if "isin" in normalized and "nazwa" in normalized:
            name_idx = normalized.index("nazwa")
            isin_idx = normalized.index("isin")
            if "skrót" in normalized:
                ticker_idx = normalized.index("skrót")
            elif "skrot" in normalized:
                ticker_idx = normalized.index("skrot")
            break

    if name_idx is None or isin_idx is None:
        logger.warning(
            "Could not locate Nazwa/ISIN header columns in %s quotations table.", market
        )
        return []

    seen_isins: set[str] = set()
    instruments: list[InstrumentUpsertRow] = []

    for row in parser.rows:
        required_max = max(
            idx for idx in (name_idx, isin_idx, ticker_idx) if idx is not None
        )
        if len(row) <= required_max:
            continue

        isin = row[isin_idx].strip().upper()
        if not _ISIN_PATTERN.match(isin) or isin in seen_isins:
            continue

        company_name = row[name_idx].strip() or None
        gpw_ticker = (
            row[ticker_idx].strip().upper()
            if ticker_idx is not None and row[ticker_idx].strip()
            else None
        )
        seen_isins.add(isin)
        instruments.append(
            InstrumentUpsertRow(
                isin=isin,
                bossa_name=None,
                gpw_ticker=gpw_ticker,
                company_name=company_name,
                market=market,
                source="gpw",
            )
        )

    return instruments


async def fetch_gpw_instruments(
    client: httpx.AsyncClient,
    markets: Sequence[str] = ("GPW", "NC"),
    timeout: float = 20.0,
) -> list[InstrumentUpsertRow]:
    """Fetch official GPW Main Market and/or NewConnect instrument lists."""
    market_urls: dict[str, str] = {
        "GPW": GPW_MAIN_QUOTATIONS_URL,
        "NC": NEWCONNECT_QUOTATIONS_URL,
    }
    combined: dict[str, InstrumentUpsertRow] = {}

    for market in markets:
        code = market.strip().upper()
        url = market_urls.get(code)
        if url is None:
            logger.warning("Ignoring unknown market code: %r", market)
            continue

        logger.info("Fetching official %s instrument list from %s", code, url)
        response = await client.get(
            url,
            headers=GPW_BROWSER_HEADERS,
            timeout=timeout,
            follow_redirects=True,
        )
        response.raise_for_status()
        rows = parse_gpw_quotations_html(response.text, market=code)
        logger.info("Parsed %d instruments from %s.", len(rows), code)
        for row in rows:
            combined.setdefault(row.isin, row)

    return list(combined.values())


def parse_bossa_instrument_page(html_text: str) -> tuple[str | None, str | None]:
    """Extract (bossa_name, isin) from a bossa.pl/notowania/instrumenty/<TICKER> page."""
    isin_match = _BOSSA_ISIN_FIELD_PATTERN.search(html_text)
    isin = isin_match.group(1).upper() if isin_match else None

    bossa_name: str | None = None
    h1_match = _BOSSA_H1_PATTERN.search(html_text)
    if h1_match:
        h1_text = " ".join(_HTML_TAG_RE.sub(" ", h1_match.group(1)).split())
        parts = h1_text.split()
        if parts:
            bossa_name = parts[0].strip().upper()

    return (bossa_name, isin)


async def enrich_from_bossa_web(
    client: httpx.AsyncClient,
    instruments: list[InstrumentUpsertRow],
    max_concurrent: int = 8,
    timeout: float = 10.0,
) -> tuple[list[InstrumentUpsertRow], int, int]:
    """Query bossa.pl instrument pages by GPW ticker to confirm bossa_name."""
    semaphore = asyncio.Semaphore(max_concurrent)

    async def probe_one(row: InstrumentUpsertRow) -> tuple[InstrumentUpsertRow, bool]:
        if not row.gpw_ticker:
            return (row, False)
        url = BOSSA_INSTRUMENT_URL_TEMPLATE.format(ticker=row.gpw_ticker)
        try:
            async with semaphore:
                response = await client.get(
                    url,
                    headers=GPW_BROWSER_HEADERS,
                    timeout=timeout,
                    follow_redirects=True,
                )
            if response.status_code != 200:
                return (row, False)
            bossa_name, page_isin = parse_bossa_instrument_page(response.text)
            if bossa_name and (page_isin is None or page_isin == row.isin):
                return (
                    InstrumentUpsertRow(
                        isin=row.isin,
                        bossa_name=bossa_name,
                        gpw_ticker=row.gpw_ticker,
                        company_name=row.company_name,
                        market=row.market,
                        source="bossa_web",
                    ),
                    True,
                )
        except httpx.HTTPError as exc:
            logger.debug("BOSSA lookup failed for %s: %s", row.gpw_ticker, exc)
        return (row, False)

    results = await asyncio.gather(*(probe_one(row) for row in instruments))
    enriched = [item[0] for item in results]
    matched = sum(1 for _, ok in results if ok)
    unmatched = len(results) - matched
    return (enriched, matched, unmatched)


def _extract_row_field(
    row: dict[str, Any],
    candidate_keys: tuple[str, ...],
) -> str | None:
    """Look up the first non-empty string value among candidate column names."""
    lowered = {
        str(k).strip().lower().strip("<>"): v for k, v in row.items() if k is not None
    }
    for key in candidate_keys:
        val = lowered.get(key)
        if val is not None:
            text = str(val).strip()
            if text and text.lower() not in ("nan", "none", "null"):
                return text
    return None


def _build_bossa_entries_from_dicts(
    records: Sequence[dict[str, Any]],
) -> list[BossaLocalEntry]:
    """Convert raw dict rows (from CSV or Parquet) into deduplicated BossaLocalEntry items."""
    seen: set[tuple[str, str | None]] = set()
    entries: list[BossaLocalEntry] = []

    for row in records:
        bossa_name = _extract_row_field(
            row,
            ("bossa_name", "ticker", "name", "symbol", "instrument", "paper", "nazwa"),
        )
        if not bossa_name:
            continue

        raw_isin = _extract_row_field(row, ("isin", "isin_code", "kod_isin"))
        isin = (
            raw_isin.upper()
            if raw_isin and _ISIN_PATTERN.match(raw_isin.upper())
            else None
        )
        raw_gpw = _extract_row_field(
            row, ("gpw_ticker", "skrot", "skrót", "short_name")
        )
        gpw_ticker = raw_gpw.upper() if raw_gpw else None
        company_name = _extract_row_field(
            row, ("company_name", "issuer", "full_name", "spolka")
        )
        market = _extract_row_field(row, ("market", "rynek", "exchange"))

        dedup_key = (bossa_name.upper(), isin)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        entries.append(
            BossaLocalEntry(
                bossa_name=bossa_name,
                isin=isin,
                gpw_ticker=gpw_ticker,
                company_name=company_name,
                market=market.upper() if market else None,
            )
        )
    return entries


def load_bossa_file(file_path: Path) -> list[BossaLocalEntry]:
    """Load local BOSSA instrument names from a CSV, TSV, LST, TXT, or Parquet file."""
    if not file_path.is_file():
        raise FileNotFoundError(f"BOSSA file not found: {file_path}")

    suffix = file_path.suffix.lower()
    if suffix == ".parquet":
        return _load_bossa_parquet(file_path)

    raw_text = file_path.read_text(encoding="utf-8-sig")
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return []

    # Support MetaStock .lst / plain newline-separated symbol lists (e.g. "CDPROJEKT.mst")
    first_line = lines[0]
    if suffix in (".lst", ".txt") and not any(
        sep in first_line for sep in (",", ";", "\t")
    ):
        entries: list[BossaLocalEntry] = []
        seen_names: set[str] = set()
        for line in lines:
            symbol = line.removesuffix(".mst").removesuffix(".MST").strip()
            if symbol and symbol.upper() not in seen_names:
                seen_names.add(symbol.upper())
                entries.append(BossaLocalEntry(bossa_name=symbol))
        return entries

    try:
        dialect = csv.Sniffer().sniff("\n".join(lines[:10]), delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ";" if ";" in first_line else ("\t" if "\t" in first_line else ",")

    reader = csv.DictReader(lines, delimiter=delimiter)
    return _build_bossa_entries_from_dicts(list(reader))


def _load_bossa_parquet(file_path: Path) -> list[BossaLocalEntry]:
    """Read a Parquet BOSSA dataset using pyarrow, polars, or pandas if installed."""
    try:
        import pyarrow.parquet as pq  # Lazy import: optional dependency for --bossa-file *.parquet

        table = pq.read_table(file_path)
        return _build_bossa_entries_from_dicts(table.to_pylist())
    except ImportError:
        pass

    try:
        import polars as pl  # Lazy import: optional dependency for --bossa-file *.parquet

        return _build_bossa_entries_from_dicts(pl.read_parquet(file_path).to_dicts())
    except ImportError:
        pass

    try:
        import pandas as pd  # Lazy import: optional dependency for --bossa-file *.parquet

        return _build_bossa_entries_from_dicts(
            pd.read_parquet(file_path).to_dict(orient="records")
        )
    except ImportError as exc:
        raise RuntimeError(
            "Reading .parquet files requires pyarrow, polars, or pandas in the active environment "
            "(or convert the file to CSV)."
        ) from exc


def merge_bossa_entries(
    gpw_instruments: list[InstrumentUpsertRow],
    bossa_entries: list[BossaLocalEntry],
) -> tuple[list[InstrumentUpsertRow], int, list[str]]:
    """Match local BOSSA entries onto GPW/NC instruments and return (merged, matched_count, unmatched_names)."""
    by_isin: dict[str, InstrumentUpsertRow] = {row.isin: row for row in gpw_instruments}
    by_ticker: dict[str, str] = {}
    by_company_norm: dict[str, str] = {}

    for row in gpw_instruments:
        if row.gpw_ticker:
            by_ticker.setdefault(row.gpw_ticker.upper(), row.isin)
        if row.company_name:
            norm_name = normalize_lookup_key(row.company_name)
            if norm_name:
                by_company_norm.setdefault(norm_name, row.isin)

    matched_count = 0
    unmatched_names: list[str] = []

    for entry in bossa_entries:
        target_isin: str | None = None

        if entry.isin and entry.isin in by_isin:
            target_isin = entry.isin
        elif entry.gpw_ticker and entry.gpw_ticker.upper() in by_ticker:
            target_isin = by_ticker[entry.gpw_ticker.upper()]
        elif entry.bossa_name.upper() in by_ticker:
            target_isin = by_ticker[entry.bossa_name.upper()]
        else:
            norm_bossa = normalize_lookup_key(entry.bossa_name)
            norm_company = normalize_lookup_key(entry.company_name)
            if norm_bossa in by_company_norm:
                target_isin = by_company_norm[norm_bossa]
            elif norm_company and norm_company in by_company_norm:
                target_isin = by_company_norm[norm_company]

        if target_isin is not None:
            existing = by_isin[target_isin]
            by_isin[target_isin] = InstrumentUpsertRow(
                isin=existing.isin,
                bossa_name=entry.bossa_name,
                gpw_ticker=existing.gpw_ticker or entry.gpw_ticker,
                company_name=existing.company_name or entry.company_name,
                market=existing.market or entry.market,
                source="bossa_eod",
            )
            matched_count += 1
        elif entry.isin is not None:
            # Foreign or off-list instrument that already includes a valid ISIN
            by_isin[entry.isin] = InstrumentUpsertRow(
                isin=entry.isin,
                bossa_name=entry.bossa_name,
                gpw_ticker=entry.gpw_ticker,
                company_name=entry.company_name or entry.bossa_name,
                market=entry.market or "FOREIGN",
                source="bossa_eod",
            )
            matched_count += 1
        else:
            unmatched_names.append(entry.bossa_name)

    return (list(by_isin.values()), matched_count, unmatched_names)


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for instrument synchronization."""
    parser = argparse.ArgumentParser(
        description="Sync GPW/NewConnect ISINs, tickers, and BOSSA names into poller.instrument_map."
    )
    parser.add_argument(
        "--bossa-file",
        type=Path,
        default=None,
        help="Optional path to a local BOSSA CSV, TSV, LST, TXT, or Parquet file.",
    )
    parser.add_argument(
        "--markets",
        type=str,
        default="GPW,NC",
        help="Comma-separated official markets to fetch (default: GPW,NC).",
    )
    parser.add_argument(
        "--verify-bossa",
        action="store_true",
        help="Query bossa.pl instrument pages by GPW ticker to confirm bossa_name.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and match instruments without writing to PostgreSQL.",
    )
    return parser


async def run_sync_instruments(
    markets: Sequence[str] = ("GPW", "NC"),
    bossa_file: Path | None = None,
    verify_bossa: bool = False,
    dry_run: bool = False,
    dsn: str | None = None,
    db: PollerDB | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncSummary:
    """Fetch official GPW/NC listings, optionally join BOSSA names, and upsert to DB."""
    owns_client = client is None
    http_client = client or httpx.AsyncClient()
    try:
        instruments = await fetch_gpw_instruments(http_client, markets=markets)
        gpw_count = len(instruments)

        bossa_loaded = 0
        matched = 0
        unmatched = 0

        if bossa_file is not None:
            bossa_entries = load_bossa_file(bossa_file)
            bossa_loaded = len(bossa_entries)
            instruments, matched, unmatched_names = merge_bossa_entries(
                instruments, bossa_entries
            )
            unmatched = len(unmatched_names)
            logger.info(
                "BOSSA file matching: loaded=%d matched=%d unmatched=%d",
                bossa_loaded,
                matched,
                unmatched,
            )
            if unmatched_names:
                preview = ", ".join(unmatched_names[:15])
                suffix = (
                    f" (+{len(unmatched_names) - 15} more)"
                    if len(unmatched_names) > 15
                    else ""
                )
                logger.warning("Unmatched BOSSA symbols: %s%s", preview, suffix)

        if verify_bossa:
            instruments, web_matched, web_unmatched = await enrich_from_bossa_web(
                http_client, instruments
            )
            matched += web_matched
            unmatched += web_unmatched
            logger.info(
                "BOSSA web verification: matched=%d unmatched=%d",
                web_matched,
                web_unmatched,
            )
    finally:
        if owns_client:
            await http_client.aclose()

    if dry_run:
        logger.info(
            "Dry run complete: would upsert %d instruments (matched=%d, unmatched=%d).",
            len(instruments),
            matched,
            unmatched,
        )
        for sample in instruments[:10]:
            logger.info(
                "  sample: isin=%s ticker=%s bossa_name=%s company=%s market=%s source=%s",
                sample.isin,
                sample.gpw_ticker,
                sample.bossa_name,
                sample.company_name,
                sample.market,
                sample.source,
            )
        return SyncSummary(
            gpw_fetched=gpw_count,
            bossa_loaded=bossa_loaded,
            matched=matched,
            unmatched=unmatched,
            upserted=0,
        )

    target_db = db
    if target_db is None:
        if not dsn:
            raise ValueError("Database DSN is required unless --dry-run is set.")
        target_db = PollerDB(dsn=dsn)

    async with target_db:
        upserted = await target_db.upsert_instrument_map(instruments)

    logger.info(
        "Synced poller.instrument_map: upserted=%d (gpw_fetched=%d, matched=%d, unmatched=%d).",
        upserted,
        gpw_count,
        matched,
        unmatched,
    )
    return SyncSummary(
        gpw_fetched=gpw_count,
        bossa_loaded=bossa_loaded,
        matched=matched,
        unmatched=unmatched,
        upserted=upserted,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for instrument synchronization."""
    args = build_arg_parser().parse_args(argv)
    configure_logging("INFO")

    markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]
    dsn: str | None = None
    if not args.dry_run:
        config = load_config()
        configure_logging(config.log_level)
        dsn = config.database_url

    asyncio.run(
        run_sync_instruments(
            markets=markets,
            bossa_file=args.bossa_file,
            verify_bossa=args.verify_bossa,
            dry_run=args.dry_run,
            dsn=dsn,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
