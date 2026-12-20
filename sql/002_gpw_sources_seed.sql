-- Migration 002: Verified GPW (WSE) & Polish financial news seed sources
-- Idempotent seed script for `poller.sources`.
-- Every endpoint below was verified live without WAF challenges or browser automation.

INSERT INTO poller.sources (name, source_type, url_or_handle, is_active)
VALUES
    -- Official Warsaw Stock Exchange ESPI/EBI company disclosures (includes issuer name, ISIN, geru_id, report number)
    (
        'GPW ESPI/EBI Komunikaty',
        'espi',
        'https://www.gpw.pl/komunikaty',
        TRUE
    ),
    -- Bankier.pl ESPI/EBI RSS mirror (supports Last-Modified conditional polling)
    (
        'Bankier.pl ESPI/EBI',
        'rss',
        'https://www.bankier.pl/rss/espi.xml',
        TRUE
    ),
    -- Official GPW exchange operational notices (suspensions, ex-dividend adjustments, admissions)
    (
        'GPW Komunikaty Giełdowe',
        'rss',
        'https://www.gpw.pl/rss_komunikaty',
        TRUE
    ),
    -- Bankier.pl Warsaw Stock Exchange & equities news (supports Last-Modified)
    (
        'Bankier.pl Giełda',
        'rss',
        'https://www.bankier.pl/rss/gielda.xml',
        TRUE
    ),
    -- Bankier.pl general financial & macroeconomic news (supports Last-Modified)
    (
        'Bankier.pl Wiadomości',
        'rss',
        'https://www.bankier.pl/rss/wiadomosci.xml',
        TRUE
    ),
    -- Strefa Inwestorów articles and market analyses (supports ETag and Last-Modified)
    (
        'Strefa Inwestorów',
        'rss',
        'https://strefainwestorow.pl/rss.xml',
        TRUE
    ),
    -- PAP MediaRoom Business & Finance press releases (open RSS; biznes.pap.pl is gated by Incapsula WAF)
    (
        'PAP MediaRoom Biznes i Finanse',
        'rss',
        'https://pap-mediaroom.pl/kategoria/biznes-i-finanse/rss.xml',
        TRUE
    )
ON CONFLICT (url_or_handle) DO NOTHING;
