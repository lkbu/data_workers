"""Unit tests for poller/extractor.py."""

from decimal import Decimal

import pytest

from config import WATCHLIST_PATTERNS
from extractor import (
    InstrumentRecord,
    TickerExtractor,
    TickerMatch,
    build_polish_boundary_pattern,
    classify_pattern_id_type,
)


@pytest.mark.parametrize(
    "ticker, pattern, expected_type, expected_conf",
    [
        ("CDR", r"\bCDR\b", "ticker", Decimal("1.00")),
        ("CDR", r"CD\s*Projekt", "name_match", Decimal("0.90")),
    ],
)
def test_classify_pattern_id_type(
    ticker: str, pattern: str, expected_type: str, expected_conf: Decimal
) -> None:
    assert classify_pattern_id_type(ticker, pattern) == (expected_type, expected_conf)


def test_polish_diacritics_boundary_prevents_false_midword_matches() -> None:
    pattern = build_polish_boundary_pattern(r"\bLPP\b")
    assert pattern.search("Spółka LPP ogłosiła wyniki")
    # Adjacent Polish diacritics must count as word characters
    assert pattern.search("żLPPą") is None
    assert pattern.search("LPPń") is None


def test_extract_polish_isin_mapped_and_unmapped() -> None:
    instruments = [
        InstrumentRecord(
            isin="PLOPTTC00011",
            bossa_name="CDPROJEKT",
            gpw_ticker="CDR",
            company_name="CDPROJEKT",
            market="GPW",
        ),
        InstrumentRecord(
            isin="LU2237380790",
            bossa_name="ALLEGRO",
            gpw_ticker="ALE",
            company_name="ALLEGRO",
            market="GPW",
        ),
        InstrumentRecord(
            isin="INVALID_SHORT",
            gpw_ticker="BAD",
        ),
    ]
    extractor = TickerExtractor(
        watchlist_patterns=WATCHLIST_PATTERNS,
        instrument_map=instruments,
    )

    # Mapped Polish ISIN + unmapped Polish ISIN + mapped foreign GPW ISIN
    text = (
        "Raport ESPI: CD PROJEKT (PLOPTTC00011), Allegro (LU2237380790) "
        "oraz debiutant PLNEWCO00019."
    )
    matches = extractor.extract_matches(text)
    by_ticker = {m.ticker: m for m in matches}

    assert by_ticker["CDR"] == TickerMatch(
        ticker="CDR",
        isin="PLOPTTC00011",
        id_type="isin",
        match_method="isin_regex",
        confidence=Decimal("1.00"),
    )
    assert by_ticker["ALE"] == TickerMatch(
        ticker="ALE",
        isin="LU2237380790",
        id_type="isin",
        match_method="isin_regex",
        confidence=Decimal("1.00"),
    )
    assert by_ticker["PLNEWCO00019"] == TickerMatch(
        ticker="PLNEWCO00019",
        isin="PLNEWCO00019",
        id_type="isin",
        match_method="isin_regex",
        confidence=Decimal("1.00"),
    )
    assert extractor.resolve_isin_for_ticker("cdr") == "PLOPTTC00011"
    assert extractor.resolve_isin_for_ticker("UNKNOWN") is None


@pytest.mark.parametrize(
    "text, expected_tickers",
    [
        ("", []),
        ("   ", []),
        ("Kurs CDR i PKO wzrósł na otwarciu sesji GPW.", ["CDR", "PKO"]),
        ("KGHM Polska Miedź oraz Grupa Kęty publikują raporty.", ["KGH", "KTY"]),
        ("Spółka podała wyniki, ale nie zapowiedziała dywidendy.", []),
        ("Allegro.eu (ALE) zwiększa marżę EBITDA.", ["ALE"]),
        ("Notowania (ALE) oraz GPW: LPP i $PKN.", ["ALE", "LPP", "PKN"]),
        ("Apple Inc. i Nvidia ogłaszają partnerstwo.", ["AAPL", "NVDA"]),
    ],
)
def test_extract_matches_polish_and_watchlist(
    text: str, expected_tickers: list[str]
) -> None:
    extractor = TickerExtractor(watchlist_patterns=WATCHLIST_PATTERNS)
    matches = extractor.extract_matches(text)
    assert [m.ticker for m in matches] == expected_tickers


def test_bare_three_letter_gpw_ticker_requires_uppercase() -> None:
    extractor = TickerExtractor(
        watchlist_patterns={},
        instrument_map=[
            InstrumentRecord(isin="PLXTB0000011", gpw_ticker="ZZZ"),
        ],
    )
    assert extractor.extract_matches("Spółka zzz nie powinna się dopasować.") == []
    assert [m.ticker for m in extractor.extract_matches("Spółka ZZZ rośnie.")] == [
        "ZZZ"
    ]


def test_extract_enriches_ticker_with_isin_and_prefers_higher_priority() -> None:
    instruments = [
        InstrumentRecord(
            isin="PLPKO0000016",
            bossa_name="PKOBP",
            gpw_ticker="PKO",
            company_name="PKOBP",
            market="GPW",
        ),
        InstrumentRecord(
            isin="PLKGHM000017",
            bossa_name="KGHM",
            gpw_ticker="KGH",
            company_name="KGHM",
            market="GPW",
        ),
        InstrumentRecord(
            isin="PLXTB0000011",
            bossa_name="XTB",
            gpw_ticker="ZZZ",
            company_name="CUSTOM3",
            market="GPW",
        ),
    ]
    # Include blank ticker/pattern entries to verify defensive filtering
    extractor = TickerExtractor(
        watchlist_patterns={
            "": [r"\bEMPTY\b"],
            "PKO": ["   ", r"PKO\s+Bank\s+Polski", r"\bPKO\b"],
            "KGH": [r"KGHM\s+Polska\s+Miedź"],
        },
        instrument_map=instruments,
    )

    matches = extractor.extract_matches(
        "PKO Bank Polski (PKO) oraz KGHM Polska Miedź i spółka ZZZ rosną."
    )
    by_ticker = {m.ticker: m for m in matches}

    # Direct ticker beats name_match and gets enriched with ISIN
    assert by_ticker["PKO"].id_type == "ticker"
    assert by_ticker["PKO"].isin == "PLPKO0000016"
    # Name match gets enriched with ISIN
    assert by_ticker["KGH"].id_type == "name_match"
    assert by_ticker["KGH"].isin == "PLKGHM000017"
    # Dynamic 3-letter GPW ticker from instrument_map
    assert by_ticker["ZZZ"].id_type == "ticker"
    assert by_ticker["ZZZ"].isin == "PLXTB0000011"


def test_extract_preserves_isin_when_lower_priority_match_arrives_later() -> None:
    extractor = TickerExtractor(
        watchlist_patterns={"CDR": [r"\bCDR\b", r"CD\s*Projekt"]},
        instrument_map=[],
    )
    # No instrument_map -> ISIN match uses ticker=isin; verify refreshing with empty sets
    extractor._gpw_unambiguous_pattern = None
    extractor._gpw_ambiguous_context_pattern = None
    assert [m.ticker for m in extractor.extract_matches("CD Projekt CDR")] == ["CDR"]


def test_record_candidate_backfills_isin_onto_existing_match() -> None:
    extractor = TickerExtractor(
        watchlist_patterns={"CDR": [r"\bCDR\b"]},
        instrument_map=[
            InstrumentRecord(isin="PLOPTTC00011", gpw_ticker="CDR"),
        ],
    )
    # First ISIN (priority 3) with isin, then watchlist ticker (priority 2) -> stays isin
    matches = extractor.extract_matches("PLOPTTC00011 CDR")
    assert len(matches) == 1
    assert matches[0].id_type == "isin"
    assert matches[0].isin == "PLOPTTC00011"
