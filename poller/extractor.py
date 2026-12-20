"""Ticker and Polish ISIN extraction with Polish diacritic support."""

from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Iterable

# Polish-aware word boundary classes so diacritics (ą, ć, ę, ł, ń, ó, ś, ź, ż)
# are treated as word characters and never cause spurious mid-word splits.
_WORD_CHARS = "A-Za-z0-9ĄĆĘŁŃÓŚŹŻąćęłńóśźż"
_LEFT_BOUNDARY = rf"(?<![{_WORD_CHARS}])"
_RIGHT_BOUNDARY = rf"(?![{_WORD_CHARS}])"

# Polish ISIN format: PL + 9 uppercase alphanumerics + 1 check digit (12 chars total)
POLISH_ISIN_PATTERN = re.compile(
    rf"{_LEFT_BOUNDARY}(PL[A-Z0-9]{{9}}[0-9]){_RIGHT_BOUNDARY}",
    re.IGNORECASE,
)

# General ISO 6166 ISIN pattern (used only to match foreign ISINs known in instrument_map,
# e.g. LU2237380790 for Allegro or USU827061099 for Silvair traded on GPW).
GENERIC_ISIN_PATTERN = re.compile(
    rf"{_LEFT_BOUNDARY}([A-Z]{{2}}[A-Z0-9]{{9}}[0-9]){_RIGHT_BOUNDARY}",
    re.IGNORECASE,
)

# Default 3-letter GPW tickers recognized even before poller.instrument_map is populated.
DEFAULT_GPW_TICKERS: frozenset[str] = frozenset(
    {
        "CDR",
        "PKO",
        "KGH",
        "PKN",
        "LPP",
        "ALE",
        "PEO",
        "PZU",
        "DNP",
        "SPL",
        "KTY",
        "KRU",
        "MBK",
        "ALR",
        "BDX",
        "PGE",
        "OPL",
        "CPS",
        "JSW",
        "XTB",
        "11B",
        "ACP",
        "CCC",
        "ENA",
        "EUR",
        "GPW",
        "ING",
        "MIL",
        "MRC",
        "NEU",
        "PEP",
        "PKP",
        "TPE",
        "TXT",
    }
)

# 3-letter GPW tickers that collide with common Polish/English words or acronyms.
# These only match when uppercase in explicit ticker contexts (e.g. "(ALE)", "GPW: ALE",
# "$ALE") or standalone uppercase in headlines/ticker tags, avoiding lowercase prose hits.
AMBIGUOUS_SHORT_TICKERS: frozenset[str] = frozenset(
    {
        "ALE",
        "ALL",
        "ART",
        "BAR",
        "BIO",
        "BIT",
        "BUS",
        "CAR",
        "CAT",
        "CIE",
        "COM",
        "DLA",
        "DOM",
        "ECO",
        "END",
        "ERA",
        "EUR",
        "FAN",
        "FOR",
        "GAS",
        "GPW",
        "ING",
        "KOT",
        "LAS",
        "LOK",
        "LOT",
        "MAN",
        "MAX",
        "MED",
        "MIL",
        "MOC",
        "NET",
        "NEW",
        "NIE",
        "NOW",
        "OKO",
        "ONE",
        "PAN",
        "PAS",
        "PAY",
        "PEP",
        "PIS",
        "POD",
        "POL",
        "POR",
        "PRO",
        "RAZ",
        "RED",
        "ROK",
        "RUN",
        "SAD",
        "SEN",
        "SER",
        "SET",
        "SOK",
        "SON",
        "STO",
        "SYN",
        "TAK",
        "TEN",
        "TOP",
        "TOR",
        "TWO",
        "TXT",
        "TYP",
        "WAL",
        "WAY",
        "WIE",
        "WIN",
        "YES",
        "ZOO",
    }
)

_ID_TYPE_PRIORITY: dict[str, int] = {
    "isin": 3,
    "ticker": 2,
    "name_match": 1,
}


@dataclass(frozen=True)
class InstrumentRecord:
    """In-memory projection of a row from poller.instrument_map."""

    isin: str
    bossa_name: str | None = None
    gpw_ticker: str | None = None
    company_name: str | None = None
    market: str | None = None


@dataclass(frozen=True)
class TickerMatch:
    """A single ticker or ISIN match extracted from a news item."""

    ticker: str
    isin: str | None = None
    id_type: str = "ticker"
    match_method: str = "regex"
    confidence: Decimal = Decimal("1.00")


def build_polish_boundary_pattern(raw_pattern: str) -> re.Pattern[str]:
    """Compile a case-insensitive regex replacing ASCII \\b with Polish-aware boundaries."""
    adjusted = raw_pattern
    if adjusted.startswith(r"\b"):
        adjusted = _LEFT_BOUNDARY + adjusted[2:]
    if adjusted.endswith(r"\b"):
        adjusted = adjusted[:-2] + _RIGHT_BOUNDARY
    return re.compile(adjusted, re.IGNORECASE)


def classify_pattern_id_type(ticker: str, raw_pattern: str) -> tuple[str, Decimal]:
    """Determine whether a watchlist regex matches the ticker directly or a company name."""
    stripped = re.sub(r"\\b", "", raw_pattern).strip()
    if stripped.upper() == ticker.upper():
        return ("ticker", Decimal("1.00"))
    return ("name_match", Decimal("0.90"))


class TickerExtractor:
    """Extract GPW tickers, watchlist symbols, and Polish ISINs from news text."""

    def __init__(
        self,
        watchlist_patterns: dict[str, list[str]] | None = None,
        instrument_map: Iterable[InstrumentRecord] | None = None,
    ) -> None:
        self._watchlist_patterns: dict[
            str, list[tuple[re.Pattern[str], str, Decimal]]
        ] = {}
        self._isin_to_record: dict[str, InstrumentRecord] = {}
        self._ticker_to_isin: dict[str, str] = {}
        self._gpw_unambiguous_pattern: re.Pattern[str] | None = None
        self._gpw_ambiguous_context_pattern: re.Pattern[str] | None = None

        self._compile_watchlist_patterns(watchlist_patterns or {})
        self.refresh_instrument_map(instrument_map or [])

    def _compile_watchlist_patterns(
        self, watchlist_patterns: dict[str, list[str]]
    ) -> None:
        compiled: dict[str, list[tuple[re.Pattern[str], str, Decimal]]] = {}
        for ticker, patterns in watchlist_patterns.items():
            canonical = ticker.strip().upper()
            if not canonical:
                continue
            entries: list[tuple[re.Pattern[str], str, Decimal]] = []
            for raw_pattern in patterns:
                if not raw_pattern.strip():
                    continue
                id_type, confidence = classify_pattern_id_type(canonical, raw_pattern)
                entries.append(
                    (build_polish_boundary_pattern(raw_pattern), id_type, confidence)
                )
            if entries:
                compiled[canonical] = entries
        self._watchlist_patterns = compiled

    def refresh_instrument_map(
        self, instrument_map: Iterable[InstrumentRecord]
    ) -> None:
        """Rebuild ISIN/ticker lookup indices and compiled GPW ticker patterns."""
        self._isin_to_record = {}
        self._ticker_to_isin = {}
        all_gpw_tickers: set[str] = set(DEFAULT_GPW_TICKERS)

        for record in instrument_map:
            isin = record.isin.strip().upper()
            if len(isin) != 12:
                continue
            gpw_ticker = (
                record.gpw_ticker.strip().upper() if record.gpw_ticker else None
            )
            normalized = InstrumentRecord(
                isin=isin,
                bossa_name=record.bossa_name.strip() if record.bossa_name else None,
                gpw_ticker=gpw_ticker,
                company_name=record.company_name.strip()
                if record.company_name
                else None,
                market=record.market.strip().upper() if record.market else None,
            )
            self._isin_to_record[isin] = normalized
            if gpw_ticker:
                self._ticker_to_isin.setdefault(gpw_ticker, isin)
                if len(gpw_ticker) == 3 and gpw_ticker.isalnum():
                    all_gpw_tickers.add(gpw_ticker)

        unambiguous = sorted(all_gpw_tickers - AMBIGUOUS_SHORT_TICKERS)
        ambiguous = sorted(all_gpw_tickers & AMBIGUOUS_SHORT_TICKERS)

        joined = "|".join(re.escape(t) for t in unambiguous)
        # Match bare 3-letter GPW tickers case-sensitively (uppercase only) so
        # ordinary lowercase Polish words (e.g. "dom", "sen", "las") do not trigger
        # false positives once instrument_map holds hundreds of tickers.
        self._gpw_unambiguous_pattern = re.compile(
            rf"{_LEFT_BOUNDARY}({joined}){_RIGHT_BOUNDARY}"
        )

        joined_amb = "|".join(re.escape(t) for t in ambiguous)
        # Match ambiguous 3-letter tickers (e.g. ALE) only when uppercase in
        # explicit ticker formatting: (ALE), [ALE], $ALE, GPW: ALE, or WSE: ALE.
        self._gpw_ambiguous_context_pattern = re.compile(
            rf"(?:[\(\[\$]|(?:GPW|WSE|TICKER)\s*[:\-]\s*)({joined_amb})(?=[\)\]\s,.;:]|$)"
        )

    def resolve_isin_for_ticker(self, ticker: str) -> str | None:
        """Return the mapped ISIN for a ticker, or None if unavailable."""
        return self._ticker_to_isin.get(ticker.upper())

    def extract_matches(self, text: str) -> list[TickerMatch]:
        """Extract deduplicated TickerMatch objects from combined title + body_text."""
        if not text or not text.strip():
            return []

        best_by_ticker: dict[str, TickerMatch] = {}

        def record_candidate(candidate: TickerMatch) -> None:
            existing = best_by_ticker.get(candidate.ticker)
            if existing is None:
                best_by_ticker[candidate.ticker] = candidate
                return
            existing_rank = (
                _ID_TYPE_PRIORITY.get(existing.id_type, 0),
                existing.confidence,
            )
            new_rank = (
                _ID_TYPE_PRIORITY.get(candidate.id_type, 0),
                candidate.confidence,
            )
            if new_rank > existing_rank:
                enriched_isin = candidate.isin or existing.isin
                best_by_ticker[candidate.ticker] = TickerMatch(
                    ticker=candidate.ticker,
                    isin=enriched_isin,
                    id_type=candidate.id_type,
                    match_method=candidate.match_method,
                    confidence=candidate.confidence,
                )

        # 1. Extract Polish ISINs (and any known foreign ISINs present in instrument_map)
        seen_isins: set[str] = set()
        for match in POLISH_ISIN_PATTERN.finditer(text):
            seen_isins.add(match.group(1).upper())
        for match in GENERIC_ISIN_PATTERN.finditer(text):
            code = match.group(1).upper()
            if code in self._isin_to_record:
                seen_isins.add(code)

        for isin_code in sorted(seen_isins):
            instrument = self._isin_to_record.get(isin_code)
            resolved_ticker = (
                instrument.gpw_ticker
                if instrument and instrument.gpw_ticker
                else isin_code
            )
            record_candidate(
                TickerMatch(
                    ticker=resolved_ticker,
                    isin=isin_code,
                    id_type="isin",
                    match_method="isin_regex",
                    confidence=Decimal("1.00"),
                )
            )

        # 2. Extract watchlist ticker and company-name patterns (case-insensitive)
        for ticker, compiled_entries in self._watchlist_patterns.items():
            for compiled_regex, id_type, confidence in compiled_entries:
                if compiled_regex.search(text):
                    record_candidate(
                        TickerMatch(
                            ticker=ticker,
                            isin=self._ticker_to_isin.get(ticker),
                            id_type=id_type,
                            match_method="regex",
                            confidence=confidence,
                        )
                    )

        # 3. Extract 3-letter GPW tickers (unambiguous case-insensitive + ambiguous contextual)
        if self._gpw_unambiguous_pattern is not None:
            for match in self._gpw_unambiguous_pattern.finditer(text):
                ticker = match.group(1).upper()
                record_candidate(
                    TickerMatch(
                        ticker=ticker,
                        isin=self._ticker_to_isin.get(ticker),
                        id_type="ticker",
                        match_method="gpw_ticker_regex",
                        confidence=Decimal("1.00"),
                    )
                )

        if self._gpw_ambiguous_context_pattern is not None:
            for match in self._gpw_ambiguous_context_pattern.finditer(text):
                ticker = match.group(1).upper()
                record_candidate(
                    TickerMatch(
                        ticker=ticker,
                        isin=self._ticker_to_isin.get(ticker),
                        id_type="ticker",
                        match_method="gpw_ticker_regex",
                        confidence=Decimal("1.00"),
                    )
                )

        return sorted(best_by_ticker.values(), key=lambda m: m.ticker)
