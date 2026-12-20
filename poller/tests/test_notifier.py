"""Unit tests for poller/notifier.py."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any

import httpx
import pytest

from extractor import TickerMatch
from notifier import MAX_SNIPPET_LENGTH, TelegramNotifier, format_news_alert


def test_format_news_alert_escapes_html_and_truncates_snippet() -> None:
    matches = [
        TickerMatch(ticker="CDR", isin="PLOPTTC00011", id_type="isin"),
        TickerMatch(ticker="PKO", isin=None, id_type="ticker"),
        TickerMatch(ticker="KGH"),
        TickerMatch(ticker="PKN"),
        TickerMatch(ticker="LPP"),
        TickerMatch(ticker="ALE"),
        TickerMatch(ticker="PZU", confidence=Decimal("0.90")),
    ]
    long_body = "A & B <tag> " + ("x" * (MAX_SNIPPET_LENGTH + 50))
    published = datetime(2026, 12, 19, 10, 30, tzinfo=timezone.utc)

    msg = format_news_alert(
        source_name="GPW <ESPI>",
        title="CD Projekt <Q4> & Dividend",
        url="https://www.gpw.pl/komunikat?geru_id=1&a=2",
        matches=matches,
        body_text=long_body,
        published_at=published,
    )

    assert "<b>CDR</b> (<code>PLOPTTC00011</code>)" in msg
    assert "+1 more" in msg
    assert "GPW &lt;ESPI&gt;" in msg
    assert "CD Projekt &lt;Q4&gt; &amp; Dividend" in msg
    assert "&lt;tag&gt;" in msg
    assert "…" in msg
    assert "2026-12-19 10:30 UTC" in msg
    assert 'href="https://www.gpw.pl/komunikat?geru_id=1&amp;a=2"' in msg


def test_format_news_alert_minimal_without_matches_or_url() -> None:
    msg = format_news_alert(
        source_name="Bankier",
        title="Market update",
        url=None,
        matches=[],
        body_text="Market update",
        published_at=None,
    )
    assert "<b>MARKET</b>" in msg
    assert msg.count("Market update") == 1


def test_telegram_notifier_send_success_with_thread_id() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 789}})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            notifier = TelegramNotifier(
                client=client,
                bot_token="bot123",
                chat_id="-100999",
                thread_id=42,
            )
            assert notifier.is_configured() is True
            msg_id = await notifier.send_alert("<b>Hello</b>")
            assert msg_id == 789

    asyncio.run(_run())
    assert captured["url"] == "https://api.telegram.org/botbot123/sendMessage"
    assert captured["payload"]["chat_id"] == "-100999"
    assert captured["payload"]["message_thread_id"] == 42
    assert captured["payload"]["parse_mode"] == "HTML"


@pytest.mark.parametrize(
    "status_code, body, headers, expected_log",
    [
        (429, {"ok": False, "parameters": {"retry_after": 12}}, {}, "retry_after=12"),
        (429, "rate limited", {"Retry-After": "9"}, "retry_after=9"),
        (500, "internal error", {}, "HTTP 500"),
        (200, "not-json", {}, "Invalid JSON"),
        (200, {"ok": True, "result": {}}, {}, "without message_id"),
    ],
)
def test_telegram_notifier_error_responses(
    status_code: int,
    body: Any,
    headers: dict[str, str],
    expected_log: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        if isinstance(body, dict):
            return httpx.Response(status_code, json=body, headers=headers)
        return httpx.Response(status_code, text=body, headers=headers)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            notifier = TelegramNotifier(
                client=client, bot_token="bot123", chat_id="-100999"
            )
            assert await notifier.send_alert("hi") is None

    with caplog.at_level("WARNING"):
        asyncio.run(_run())
    assert expected_log in caplog.text


def test_telegram_notifier_unconfigured_and_network_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(failing_handler)
        ) as client:
            unconfigured = TelegramNotifier(client=client, bot_token=None, chat_id=None)
            assert unconfigured.is_configured() is False
            assert await unconfigured.send_alert("ignored") is None

            configured = TelegramNotifier(
                client=client, bot_token="tok", chat_id="-1001"
            )
            assert await configured.send_alert("fail") is None

    with caplog.at_level("WARNING"):
        asyncio.run(_run())
    assert (
        "Skipping Telegram alert" in caplog.text
        or "skipping Telegram alert" in caplog.text
    )
    assert "Network error" in caplog.text
