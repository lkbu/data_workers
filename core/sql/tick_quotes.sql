SELECT
    n.ingested_at,
    nt.ticker,
    n.title,
    a.sentiment_score,
    t0.price AS price_at_news,
    t5.price AS price_plus_5m,
    ROUND(((t5.price - t0.price) / NULLIF(t0.price, 0)) * 100, 3) AS return_5m_pct
FROM poller.news_items n
JOIN poller.news_tickers nt ON nt.news_id = n.id
LEFT JOIN poller.news_analysis a ON a.news_id = n.id AND a.ticker = nt.ticker
LEFT JOIN LATERAL (
    SELECT price FROM market.ticks
    WHERE ticker = nt.ticker AND tick_time <= n.ingested_at
    ORDER BY tick_time DESC LIMIT 1
) t0 ON TRUE
LEFT JOIN LATERAL (
    SELECT price FROM market.ticks
    WHERE ticker = nt.ticker AND tick_time >= n.ingested_at + INTERVAL '5 minutes'
    ORDER BY tick_time ASC LIMIT 1
) t5 ON TRUE;