-- Migration 003: Add action_tag column to poller.news_items for keyword-driven routing
-- Idempotent migration safe to run on existing databases that already applied 001.

ALTER TABLE poller.news_items
    ADD COLUMN IF NOT EXISTS action_tag TEXT;

CREATE INDEX IF NOT EXISTS idx_news_items_action_tag
    ON poller.news_items (action_tag)
    WHERE action_tag IS NOT NULL;
