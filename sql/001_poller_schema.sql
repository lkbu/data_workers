-- Migration 001: Stock News Poller schema
-- Idempotent PostgreSQL DDL for the `poller` schema.
-- Designed to coexist with existing schemas (e.g., `mdh`, `market`) in the shared PostgreSQL instance.

CREATE SCHEMA IF NOT EXISTS poller;

-- 1. Configured news/disclosure sources (RSS feeds, GPW ESPI/EBI, APIs, X handles)
CREATE TABLE IF NOT EXISTS poller.sources (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('rss', 'x', 'api', 'espi')),
    url_or_handle TEXT NOT NULL UNIQUE,
    etag TEXT,
    last_modified TEXT,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_polled_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_sources_active_type
    ON poller.sources (source_type)
    WHERE is_active = TRUE;

-- 2. Bridge table connecting ISINs, GPW tickers, and BOSSA dataset names
CREATE TABLE IF NOT EXISTS poller.instrument_map (
    isin CHAR(12) PRIMARY KEY,
    bossa_name TEXT,
    gpw_ticker TEXT,
    company_name TEXT,
    market TEXT,
    source TEXT,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_instrument_map_bossa_name
    ON poller.instrument_map (bossa_name);

CREATE INDEX IF NOT EXISTS idx_instrument_map_gpw_ticker
    ON poller.instrument_map (gpw_ticker);

-- 3. Ingested news items and regulatory disclosures
CREATE TABLE IF NOT EXISTS poller.news_items (
    id BIGSERIAL PRIMARY KEY,
    item_hash CHAR(64) NOT NULL UNIQUE,
    source_id BIGINT NOT NULL REFERENCES poller.sources (id),
    external_id TEXT,
    title TEXT NOT NULL,
    body_text TEXT,
    url TEXT,
    published_at TIMESTAMPTZ,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    news_date DATE GENERATED ALWAYS AS (
        (COALESCE(published_at, ingested_at) AT TIME ZONE 'UTC')::DATE
    ) STORED,
    language TEXT NOT NULL DEFAULT 'pl',
    action_tag TEXT,
    raw_payload JSONB
);

CREATE INDEX IF NOT EXISTS idx_news_items_published_at
    ON poller.news_items (published_at DESC);

CREATE INDEX IF NOT EXISTS idx_news_items_ingested_at
    ON poller.news_items (ingested_at DESC);

CREATE INDEX IF NOT EXISTS idx_news_items_news_date
    ON poller.news_items (news_date);

CREATE INDEX IF NOT EXISTS idx_news_items_action_tag
    ON poller.news_items (action_tag)
    WHERE action_tag IS NOT NULL;

-- 4. Extracted ticker / ISIN matches linked to news items
CREATE TABLE IF NOT EXISTS poller.news_tickers (
    news_id BIGINT NOT NULL REFERENCES poller.news_items (id) ON DELETE CASCADE,
    ticker TEXT NOT NULL,
    isin CHAR(12) REFERENCES poller.instrument_map (isin) ON DELETE SET NULL,
    id_type TEXT NOT NULL DEFAULT 'ticker' CHECK (id_type IN ('ticker', 'isin', 'name_match')),
    match_method TEXT NOT NULL DEFAULT 'regex',
    confidence NUMERIC(3, 2) NOT NULL DEFAULT 1.00,
    PRIMARY KEY (news_id, ticker)
);

CREATE INDEX IF NOT EXISTS idx_news_tickers_ticker_news_id
    ON poller.news_tickers (ticker, news_id DESC);

CREATE INDEX IF NOT EXISTS idx_news_tickers_isin_news_id
    ON poller.news_tickers (isin, news_id DESC);

-- 5. Downstream LLM / NLP sentiment analysis results
CREATE TABLE IF NOT EXISTS poller.news_analysis (
    id BIGSERIAL PRIMARY KEY,
    news_id BIGINT NOT NULL REFERENCES poller.news_items (id) ON DELETE CASCADE,
    ticker TEXT,
    model_name TEXT NOT NULL,
    sentiment TEXT NOT NULL CHECK (sentiment IN ('positive', 'negative', 'neutral', 'mixed')),
    sentiment_score NUMERIC(4, 3),
    summary_note TEXT,
    analyzed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (news_id, ticker, model_name)
);

-- 6. Audit log of dispatched Telegram alerts
CREATE TABLE IF NOT EXISTS poller.alerts (
    id BIGSERIAL PRIMARY KEY,
    news_id BIGINT NOT NULL REFERENCES poller.news_items (id) ON DELETE CASCADE,
    telegram_chat_id TEXT NOT NULL,
    telegram_thread_id TEXT,
    telegram_msg_id BIGINT,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alerts_news_id
    ON poller.alerts (news_id);
