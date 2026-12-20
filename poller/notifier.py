"""Async Telegram Bot API notifier with HTML formatting and Supergroup Topic support."""

from datetime import datetime, timezone
import html
import logging
from typing import Any

import httpx

from extractor import TickerMatch

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_SNIPPET_LENGTH = 280


def format_news_alert(
    source_name: str,
    title: str,
    url: str | None,
    matches: list[TickerMatch],
    body_text: str | None = None,
    published_at: datetime | None = None,
) -> str:
    """Build an HTML-escaped Telegram alert message for a matched news item."""
    badges: list[str] = []
    for match in matches[:6]:
        ticker_esc = html.escape(match.ticker)
        if match.isin and match.isin != match.ticker:
            badges.append(
                f"<b>{ticker_esc}</b> (<code>{html.escape(match.isin)}</code>)"
            )
        else:
            badges.append(f"<b>{ticker_esc}</b>")

    badge_line = ", ".join(badges) if badges else "<b>MARKET</b>"
    if len(matches) > 6:
        badge_line += f" <i>+{len(matches) - 6} more</i>"

    lines = [
        f"📰 {badge_line} | <i>{html.escape(source_name)}</i>",
        f"<b>{html.escape(title.strip())}</b>",
    ]

    if body_text:
        compact = " ".join(body_text.split())
        if compact and compact.lower() != title.strip().lower():
            if len(compact) > MAX_SNIPPET_LENGTH:
                compact = compact[: MAX_SNIPPET_LENGTH - 1].rstrip() + "…"
            lines.append(html.escape(compact))

    meta_parts: list[str] = []
    if published_at is not None:
        utc_dt = published_at.astimezone(timezone.utc)
        meta_parts.append(utc_dt.strftime("%Y-%m-%d %H:%M UTC"))
    if url:
        safe_url = html.escape(url, quote=True)
        meta_parts.append(f'<a href="{safe_url}">Open article</a>')

    if meta_parts:
        lines.append(" · ".join(meta_parts))

    return "\n".join(lines)


class TelegramNotifier:
    """Async Telegram Bot API client supporting Supergroup Topics and 429 logging."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        bot_token: str | None,
        chat_id: str | None,
        thread_id: int | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._client = client
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.timeout = timeout

    def is_configured(self) -> bool:
        """Return True when both bot token and chat id are set."""
        return bool(self.bot_token and self.chat_id)

    async def send_alert(self, html_message: str) -> int | None:
        """POST an HTML alert message to Telegram and return message_id or None."""
        if not self.is_configured():
            logger.warning(
                "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID; skipping Telegram alert."
            )
            return None

        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": html_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if self.thread_id is not None:
            payload["message_thread_id"] = self.thread_id

        try:
            response = await self._client.post(
                url,
                json=payload,
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            logger.error("Network error sending Telegram alert: %s", exc)
            return None

        if response.status_code == 429:
            retry_after = self._extract_retry_after(response)
            logger.warning(
                "Telegram API rate limited (HTTP 429). retry_after=%s seconds.",
                retry_after,
            )
            return None

        if response.status_code != 200:
            logger.error(
                "Telegram API request failed with HTTP %s: %s",
                response.status_code,
                response.text[:300],
            )
            return None

        try:
            data = response.json()
        except ValueError as exc:
            logger.error("Invalid JSON returned by Telegram API: %s", exc)
            return None

        result = data.get("result") if isinstance(data, dict) else None
        msg_id = result.get("message_id") if isinstance(result, dict) else None
        if isinstance(msg_id, int):
            logger.info("Sent Telegram alert (message_id=%s).", msg_id)
            return msg_id

        logger.warning("Telegram API succeeded without message_id: %s", data)
        return None

    @staticmethod
    def _extract_retry_after(response: httpx.Response) -> int | str:
        """Extract retry_after seconds from a Telegram HTTP 429 response."""
        try:
            data = response.json()
        except ValueError:
            data = None

        if isinstance(data, dict):
            params = data.get("parameters")
            if isinstance(params, dict) and "retry_after" in params:
                return params["retry_after"]

        header_value = response.headers.get("Retry-After")
        return header_value if header_value is not None else "unknown"
