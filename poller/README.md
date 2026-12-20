# Stock News Poller (`poller/`)

Lightweight standalone async stock news and Warsaw Stock Exchange (GPW/WSE) ESPI/EBI poller.
Designed to run with minimal CPU/RAM footprint on an Ubuntu Server VM (Proxmox, 2 vCPUs) alongside existing Prefect flows while sharing the same PostgreSQL database via a dedicated `poller` schema.

## Architecture Overview

- **Isolated runtime**: Uses its own `poller/.venv` and minimal `poller/requirements.txt` (`psycopg[binary,pool]`, `httpx`, `feedparser`, `python-dotenv`). HTML parsing for GPW ESPI/EBI and quotation tables uses Python's built-in `html.parser` with zero heavy browser or scraping dependencies.
- **Modular fetchers**: `poller/main.py` dispatches active sources from `poller.sources` by `source_type` (`rss` -> `rss_fetcher.py`, `espi` -> `gpw_fetcher.py`) under an `asyncio.Semaphore` concurrency cap.
- **Conditional HTTP polling**: `rss_fetcher.py` and `gpw_fetcher.py` persist `ETag` / `Last-Modified` headers in `poller.sources` and short-circuit on HTTP `304 Not Modified`.
- **Accurate event-study timestamps**: `ingested_at = datetime.now(timezone.utc)` is captured immediately when each HTTP response arrives so downstream tick/quote joins measure reaction relative to actual arrival time.
- **Ticker & Polish ISIN extraction**: `extractor.py` pre-compiles Polish-diacritic-aware (`ą, ć, ę, ł, ń, ó, ś, ź, ż`) regexes for watchlist names, 3-letter GPW tickers (avoiding common Polish stopwords like lowercase `ale`), and ISIN codes (`PL[A-Z0-9]{9}[0-9]` plus foreign ISINs listed on GPW such as `LU2237380790`), enriched with `poller.instrument_map`.
- **Silent seeding & Telegram topics**: Passing `--seed` (or polling any source whose `last_polled_at` is `NULL`) ingests items silently without firing Telegram alerts. Alerts support Supergroup Forum Topics via `TELEGRAM_THREAD_ID` and log HTTP `429` `retry_after` responses cleanly.

---

## 1. Setup on Ubuntu Server (or Local Dev)

### Create the isolated virtual environment

```bash
cd poller
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

On Windows PowerShell:

```powershell
cd poller
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Configure environment variables

Copy `poller/.env.example` to `poller/.env` and fill in your credentials:

```bash
cp .env.example .env
```

If `DATABASE_URL` is omitted from `poller/.env`, `poller/config.py` automatically falls back to `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, and `POSTGRES_DB` from the repository root `.env`.

### Run the PostgreSQL migrations

Run the idempotent migrations against your existing PostgreSQL database (from the repository root):

```bash
psql "$DATABASE_URL" -f sql/001_poller_schema.sql
psql "$DATABASE_URL" -f sql/002_gpw_sources_seed.sql
psql "$DATABASE_URL" -f sql/003_poller_action_tag.sql
```

If PostgreSQL runs inside your Proxmox Docker Compose stack (for example container `database`):

```bash
docker exec -i <postgres_container_name> psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < sql/001_poller_schema.sql
docker exec -i <postgres_container_name> psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" < sql/002_gpw_sources_seed.sql
```

---

## 2. Sync GPW / NewConnect / BOSSA Instrument Map

`sync_instruments.py` populates `poller.instrument_map` (`isin` ↔ `bossa_name` ↔ `gpw_ticker`) using official GPW Main Market (`GPWQuotations`, ~370 instruments) and NewConnect (`NCExternalDataFrontController`, ~330 instruments) quotation tables.

```bash
cd poller
source .venv/bin/activate

# 1. Preview without touching PostgreSQL
python sync_instruments.py --dry-run

# 2. Populate all GPW + NewConnect ISINs, 3-letter tickers, and issuer names
python sync_instruments.py

# 3. Map your local BOSSA EOD/MetaStock dataset (CSV, TSV, LST, TXT, or Parquet)
python sync_instruments.py --bossa-file /path/to/bossa_instruments.csv

# 4. Optionally verify bossa_name directly against bossa.pl/notowania/instrumenty/<TICKER>
python sync_instruments.py --verify-bossa
```

The upsert uses `COALESCE(EXCLUDED.bossa_name, poller.instrument_map.bossa_name)` so re-running a GPW sync later preserves previously matched `bossa_name` values.

### Example SQL Join Against BOSSA Market Quotes

```sql
SELECT
    n.ingested_at,
    nt.ticker,
    nt.isin,
    im.bossa_name,
    n.title,
    a.sentiment_score
FROM poller.news_items n
JOIN poller.news_tickers nt ON nt.news_id = n.id
LEFT JOIN poller.instrument_map im ON im.isin = nt.isin
LEFT JOIN poller.news_analysis a ON a.news_id = n.id AND a.ticker = nt.ticker
ORDER BY n.ingested_at DESC
LIMIT 20;
```

---

## 3. Warsaw Stock Exchange (GPW / WSE) Source Evaluation

All candidate Polish financial and regulatory sources were tested live without browser automation or WAF circumvention:

| Source | Endpoint | Adapter | Conditional Headers | Typical Latency / Freshness | Notes & Decision |
| --- | --- | --- | --- | --- | --- |
| **GPW ESPI/EBI Komunikaty** | `https://www.gpw.pl/komunikaty` | `gpw_fetcher.py` (`espi`) | None (server-rendered HTML) | Lowest (~real-time upon GPW publication, 1s timestamp precision) | **Selected (primary ESPI/EBI).** Includes canonical `geru_id`, report kind (`Bieżący`/`Okresowy`), channel (`ESPI`/`EBI`), report number, full issuer name, and exact 12-char ISIN. Requires standard browser `User-Agent` (non-browser UAs receive TCP reset). |
| **Bankier.pl ESPI/EBI RSS** | `https://www.bankier.pl/rss/espi.xml` | `rss_fetcher.py` (`rss`) | `Last-Modified` | Low (~1–3 min behind GPW) | **Selected (redundant ESPI/EBI RSS).** Fast XML feed with conditional polling support and snippet body text. |
| **GPW Komunikaty Giełdowe RSS** | `https://www.gpw.pl/rss_komunikaty` | `rss_fetcher.py` (`rss`) | None | Low (~real-time exchange notices) | **Selected.** Official GPW operational notices (ex-dividend reference adjustments, trading suspensions, admissions). Note: covers exchange notices, *not* company ESPI/EBI filings. |
| **Bankier.pl Giełda RSS** | `https://www.bankier.pl/rss/gielda.xml` | `rss_fetcher.py` (`rss`) | `Last-Modified` | Medium (~5–15 min) | **Selected.** Equity market news and analyst commentary. |
| **Bankier.pl Wiadomości RSS** | `https://www.bankier.pl/rss/wiadomosci.xml` | `rss_fetcher.py` (`rss`) | `Last-Modified` | Medium (~5–15 min) | **Selected.** Macro and Polish financial headlines. |
| **Strefa Inwestorów RSS** | `https://strefainwestorow.pl/rss.xml` | `rss_fetcher.py` (`rss`) | `ETag` + `Last-Modified` (verified HTTP `304`) | Medium (~10–30 min) | **Selected.** Polish investor news and earnings/IPO coverage; lowest bandwidth due to full `304` support. |
| **PAP MediaRoom Biznes RSS** | `https://pap-mediaroom.pl/kategoria/biznes-i-finanse/rss.xml` | `rss_fetcher.py` (`rss`) | None | Medium (~5–20 min) | **Selected.** Publicly accessible PAP corporate press release RSS feed. |
| **PAP Biznes (`biznes.pap.pl/espi`)** | `https://biznes.pap.pl/espi` | — | — | — | **Excluded.** Protected by Incapsula JS WAF (`/_Incapsula_Resource`); unsuitable for lightweight HTTP polling. |
| **Stooq / BiznesRadar / StockWatch RSS** | `/n/rss.xml`, `/rss` | — | — | — | **Excluded.** Returned HTTP `404` (no public RSS feed). |

### Why this hybrid approach was chosen

Official GPW does **not** expose an RSS feed for company ESPI/EBI filings (`rss_komunikaty` only carries exchange-level administrative notices). Scraping the lightweight server-rendered `<ul id="search-result">` list on `https://www.gpw.pl/komunikaty` directly in `gpw_fetcher.py` gives:
1. Official, primary-source latency with second-level publication timestamps and canonical `geru_id` deduplication.
2. Exact issuer ISIN codes embedded directly in every report header (including foreign ISINs traded on GPW such as `LU2237380790` for Allegro), enabling deterministic joins to `poller.instrument_map`.
3. Clean modularity: any source can be enabled/disabled via `UPDATE poller.sources SET is_active = FALSE WHERE id = ...` without code changes.

---

## 4. Testing & Running the Poller

### Step 1: Seed existing items silently (no Telegram flood)

```bash
cd poller
source .venv/bin/activate
python main.py --seed
```

This runs a single polling pass over every active source in `poller.sources`, stores current items and ticker/ISIN matches in PostgreSQL, updates `last_polled_at`, and exits without sending Telegram notifications.

### Step 2: Run the continuous poller

```bash
python main.py
```

For a single non-silent check (useful for debugging alerts):

```bash
python main.py --once
```

Stop gracefully with `Ctrl+C` (`SIGINT`) or `SIGTERM`.

### Keyword-Filtered Polling (`keyword_poller.py`)

If you only want to save messages matching specific stocks, ISINs, or Polish event stems — and attach an `action_tag` cell value that governs downstream actions (`alert_immediate`, `dividend_watch`, `llm_queue`, `db_only`, etc.):

```bash
cd poller
source .venv/bin/activate

# 1. Live dry-run against GPW ESPI + Bankier + Strefa Inwestorów (no DB required)
python keyword_poller.py --dry-run --rule "skup akcji=buyback_watch" --rule "dywidend=dividend_watch"

# 2. Run with a JSON rules file: {"CDR": "alert_immediate", "dywidend": "llm_queue"}
python keyword_poller.py --rules-file rules.json --seed
python keyword_poller.py --rules-file rules.json
```

3-letter uppercase GPW tickers (e.g. `CDR`) automatically expand to their ISIN and legal name from `poller.instrument_map` so GPW ESPI filings match too. Query saved rows by their attached tag:

```sql
SELECT id, ingested_at, action_tag, raw_payload->'matched_keywords' AS matched_keywords, title, url
FROM poller.news_items
WHERE action_tag = 'llm_queue'
ORDER BY ingested_at DESC
LIMIT 20;
```

### Running the Unit Test Suite

```bash
cd poller
pytest -c pytest.ini tests
```

### Optional: Ubuntu `systemd` Service

Create `/etc/systemd/system/stock-news-poller.service`:

```ini
[Unit]
Description=Lightweight Async Stock News & GPW ESPI Poller
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=<your-ubuntu-user>
WorkingDirectory=/opt/prefect/data_workers/poller
ExecStart=/opt/prefect/data_workers/poller/.venv/bin/python main.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now stock-news-poller
journalctl -u stock-news-poller -f
```
