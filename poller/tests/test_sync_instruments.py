"""Unit tests for poller/sync_instruments.py."""

import asyncio
from pathlib import Path
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from config import PollerConfig
from db import InstrumentUpsertRow, PollerDB
import sync_instruments
from sync_instruments import (
    BossaLocalEntry,
    enrich_from_bossa_web,
    fetch_gpw_instruments,
    load_bossa_file,
    merge_bossa_entries,
    normalize_lookup_key,
    parse_bossa_instrument_page,
    parse_gpw_quotations_html,
    run_sync_instruments,
)

SAMPLE_GPW_TABLE = """
<table>
  <tr><th></th><th>Op.</th><th>Nazwa</th><th>ISIN</th><th>Skrót</th><th>Waluta</th></tr>
  <tr><td></td><td></td><td>CDPROJEKT</td><td>PLOPTTC00011</td><td>CDR</td><td>PLN</td></tr>
  <tr><td></td><td></td><td>PKOBP</td><td>PLPKO0000016</td><td>PKO</td><td>PLN</td></tr>
  <tr><td></td><td></td><td>ALLEGRO</td><td>LU2237380790</td><td>ALE</td><td>PLN</td></tr>
  <tr><td></td><td></td><td>CDPROJEKT</td><td>PLOPTTC00011</td><td>CDR</td><td>PLN</td></tr>
  <tr><td></td><td></td><td>BADROW</td><td>NOTANISIN</td><td>BAD</td><td>PLN</td></tr>
  <tr><td>short</td></tr>
</table>
"""

SAMPLE_NC_TABLE = """
<table>
  <tr><th></th><th>Nazwa</th><th>ISIN</th><th>Skrot</th></tr>
  <tr><td></td><td>7LEVELS</td><td>PL7LVLS00017</td><td>7LV</td></tr>
</table>
"""

SAMPLE_BOSSA_CDR_HTML = """
<html><body>
  <script>var recommendations = [{"isin": "PLDECOY00099"}];</script>
  <h1>CDPROJEKT <span>CDR</span></h1>
  <div class="label-title">ISIN</div>
  <div class="label-value">PLOPTTC00011</div>
</body></html>
"""


def test_parse_gpw_quotations_html_and_missing_headers() -> None:
    rows = parse_gpw_quotations_html(SAMPLE_GPW_TABLE, market="GPW")
    assert len(rows) == 3
    assert rows[0] == InstrumentUpsertRow(
        isin="PLOPTTC00011",
        bossa_name=None,
        gpw_ticker="CDR",
        company_name="CDPROJEKT",
        market="GPW",
        source="gpw",
    )

    nc_rows = parse_gpw_quotations_html(SAMPLE_NC_TABLE, market="NC")
    assert len(nc_rows) == 1
    assert nc_rows[0].gpw_ticker == "7LV"

    assert parse_gpw_quotations_html("<table><tr><td>A</td></tr></table>", "GPW") == []
    assert normalize_lookup_key("CD Projekt S.A.") == "CDPROJEKTSA"
    assert normalize_lookup_key(None) == ""


def test_fetch_gpw_instruments_and_bossa_web_enrichment() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "GPWQuotations" in url:
            return httpx.Response(200, text=SAMPLE_GPW_TABLE)
        if "NCExternalDataFrontController" in url:
            return httpx.Response(200, text=SAMPLE_NC_TABLE)
        if url.endswith("/CDR"):
            return httpx.Response(200, text=SAMPLE_BOSSA_CDR_HTML)
        if url.endswith("/PKO"):
            raise httpx.ConnectError("timeout", request=request)
        return httpx.Response(404, text="not found")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rows = await fetch_gpw_instruments(client, markets=("GPW", "NC", "UNKNOWN"))
            assert len(rows) == 4

            # Add one row without gpw_ticker to cover skip branch
            rows_with_blank = [
                *rows,
                InstrumentUpsertRow("PL0000000001", None, None, "X", "GPW", "gpw"),
            ]
            enriched, matched, unmatched = await enrich_from_bossa_web(
                client, rows_with_blank
            )
            assert matched == 1
            assert unmatched == 4
            by_isin = {r.isin: r for r in enriched}
            assert by_isin["PLOPTTC00011"].bossa_name == "CDPROJEKT"
            assert by_isin["PLOPTTC00011"].source == "bossa_web"

    asyncio.run(_run())
    assert parse_bossa_instrument_page(SAMPLE_BOSSA_CDR_HTML) == (
        "CDPROJEKT",
        "PLOPTTC00011",
    )


def test_load_bossa_file_formats_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(FileNotFoundError):
        load_bossa_file(tmp_path / "missing.csv")

    empty_file = tmp_path / "empty.csv"
    empty_file.write_text("", encoding="utf-8")
    assert load_bossa_file(empty_file) == []

    # CSV with MetaStock <TICKER> header
    csv_file = tmp_path / "bossa.csv"
    csv_file.write_text(
        "<TICKER>;ISIN;MARKET\nCDPROJEKT;PLOPTTC00011;GPW\nCDPROJEKT;PLOPTTC00011;GPW\n;PL0000000000;GPW\nAAPL;US0378331005;FOREIGN\n",
        encoding="utf-8",
    )
    csv_entries = load_bossa_file(csv_file)
    assert len(csv_entries) == 2
    assert csv_entries[0].bossa_name == "CDPROJEKT"
    assert csv_entries[0].isin == "PLOPTTC00011"
    assert csv_entries[1].market == "FOREIGN"

    # LST symbol list
    lst_file = tmp_path / "mstcgl.lst"
    lst_file.write_text("CDPROJEKT.mst\nPKOBP.MST\nCDPROJEKT.mst\n", encoding="utf-8")
    lst_entries = load_bossa_file(lst_file)
    assert [e.bossa_name for e in lst_entries] == ["CDPROJEKT", "PKOBP"]

    # Parquet via mocked pyarrow
    pq_file = tmp_path / "bossa.parquet"
    pq_file.write_bytes(b"PAR1")

    fake_table = MagicMock()
    fake_table.to_pylist.return_value = [{"bossa_name": "PKOBP", "gpw_ticker": "PKO"}]
    fake_pq = types.ModuleType("pyarrow.parquet")
    fake_pq.read_table = MagicMock(return_value=fake_table)  # type: ignore[attr-defined]
    fake_pyarrow = types.ModuleType("pyarrow")
    fake_pyarrow.parquet = fake_pq  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyarrow", fake_pyarrow)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", fake_pq)

    pq_entries = load_bossa_file(pq_file)
    assert pq_entries == [BossaLocalEntry(bossa_name="PKOBP", gpw_ticker="PKO")]

    # Parquet fallback to polars when pyarrow is unavailable
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", None)
    fake_df = MagicMock()
    fake_df.to_dicts.return_value = [{"bossa_name": "CDPROJEKT", "gpw_ticker": "CDR"}]
    fake_polars = types.ModuleType("polars")
    fake_polars.read_parquet = MagicMock(return_value=fake_df)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "polars", fake_polars)
    assert load_bossa_file(pq_file) == [
        BossaLocalEntry(bossa_name="CDPROJEKT", gpw_ticker="CDR")
    ]

    # Parquet fallback to pandas when pyarrow and polars are unavailable
    monkeypatch.setitem(sys.modules, "polars", None)
    fake_pdf = MagicMock()
    fake_pdf.to_dict.return_value = [{"bossa_name": "ALLEGRO", "gpw_ticker": "ALE"}]
    fake_pandas = types.ModuleType("pandas")
    fake_pandas.read_parquet = MagicMock(return_value=fake_pdf)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pandas", fake_pandas)
    assert load_bossa_file(pq_file) == [
        BossaLocalEntry(bossa_name="ALLEGRO", gpw_ticker="ALE")
    ]

    # RuntimeError when no parquet engine is installed
    monkeypatch.setitem(sys.modules, "pandas", None)
    with pytest.raises(RuntimeError, match="requires pyarrow, polars, or pandas"):
        load_bossa_file(pq_file)


def test_merge_bossa_entries_all_matching_strategies() -> None:
    gpw_rows = parse_gpw_quotations_html(SAMPLE_GPW_TABLE, market="GPW")
    bossa_entries = [
        BossaLocalEntry(bossa_name="CDPROJEKT", isin="PLOPTTC00011"),  # by ISIN
        BossaLocalEntry(bossa_name="PKOBP_BOSSA", gpw_ticker="PKO"),  # by gpw_ticker
        BossaLocalEntry(bossa_name="CDR"),  # by bossa_name == gpw_ticker
        BossaLocalEntry(bossa_name="ALLEGRO"),  # by normalized company_name
        BossaLocalEntry(
            bossa_name="ALT_NAME", company_name="PKOBP"
        ),  # by entry.company_name
        BossaLocalEntry(
            bossa_name="AAPL.US",
            isin="US0378331005",
            gpw_ticker="AAPL",
            company_name="Apple Inc.",
            market="FOREIGN",
        ),  # foreign ISIN addition
        BossaLocalEntry(bossa_name="UNKNOWN_SYM"),  # unmatched
    ]

    merged, matched, unmatched = merge_bossa_entries(gpw_rows, bossa_entries)
    assert matched == 6
    assert unmatched == ["UNKNOWN_SYM"]
    by_isin = {r.isin: r for r in merged}
    assert by_isin["PLOPTTC00011"].bossa_name == "CDR"
    assert by_isin["PLPKO0000016"].bossa_name == "ALT_NAME"
    assert by_isin["LU2237380790"].bossa_name == "ALLEGRO"
    assert by_isin["US0378331005"].market == "FOREIGN"


def test_run_sync_instruments_dry_run_and_upsert_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bossa_csv = tmp_path / "bossa.csv"
    bossa_csv.write_text("bossa_name\nCDPROJEKT\nMISSING1\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if "GPWQuotations" in str(request.url):
            return httpx.Response(200, text=SAMPLE_GPW_TABLE)
        return httpx.Response(200, text=SAMPLE_BOSSA_CDR_HTML)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            summary_dry = await run_sync_instruments(
                markets=("GPW",),
                bossa_file=bossa_csv,
                verify_bossa=True,
                dry_run=True,
                client=client,
            )
            assert summary_dry.gpw_fetched == 3
            assert summary_dry.bossa_loaded == 2
            assert summary_dry.upserted == 0

            with pytest.raises(ValueError, match="Database DSN is required"):
                await run_sync_instruments(
                    markets=("GPW",), dry_run=False, client=client
                )

            mock_db = MagicMock(spec=PollerDB)
            mock_db.__aenter__ = AsyncMock(return_value=mock_db)
            mock_db.__aexit__ = AsyncMock(return_value=None)
            mock_db.upsert_instrument_map = AsyncMock(return_value=3)

            summary_db = await run_sync_instruments(
                markets=("GPW",),
                dry_run=False,
                db=mock_db,
                client=client,
            )
            assert summary_db.upserted == 3
            mock_db.upsert_instrument_map.assert_awaited_once()

            # Exercise PollerDB(dsn=...) construction path when db is omitted
            monkeypatch.setattr(sync_instruments, "PollerDB", lambda dsn: mock_db)
            summary_dsn = await run_sync_instruments(
                markets=("GPW",),
                dry_run=False,
                dsn="postgresql://u:p@localhost/db",
                client=client,
            )
            assert summary_dsn.upserted == 3

    asyncio.run(_run())

    # CLI main()
    cfg = PollerConfig(database_url="postgresql://u:p@localhost/db")
    monkeypatch.setattr(sync_instruments, "load_config", lambda: cfg)
    monkeypatch.setattr(sync_instruments, "configure_logging", lambda _lvl: None)
    sync_mock = AsyncMock()
    monkeypatch.setattr(sync_instruments, "run_sync_instruments", sync_mock)

    assert sync_instruments.main(["--dry-run", "--markets", "GPW"]) == 0
    assert sync_instruments.main(["--markets", "GPW,NC"]) == 0
    assert sync_mock.await_count == 2
