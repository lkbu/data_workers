import logging
import os
import requests
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


def send_telegram_notification(
    msg: str,
    parse_mode: str | None = "HTML",
    thread_id: int | None = None,
) -> bool:
    """
    Sends a message to Telegram using bot credentials from environment variables:
    - TELEGRAM_BOT_TOKEN
    - TELEGRAM_CHAT_ID
    - TELEGRAM_THREAD_ID (optional fallback when thread_id is not passed)

    :param msg: The message content to send.
    :param parse_mode: Telegram parse_mode (default: "HTML", or None for plain text).
    :param thread_id: Optional Supergroup Forum Topic message_thread_id.
    :return: True if sent successfully, False otherwise.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        logger.warning(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in environment. Skipping Telegram notification."
        )
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, object] = {"chat_id": chat_id, "text": msg}
    if parse_mode:
        payload["parse_mode"] = parse_mode

    resolved_thread_id = thread_id
    if resolved_thread_id is None:
        raw_thread_id = os.getenv("TELEGRAM_THREAD_ID", "").strip()
        if raw_thread_id:
            try:
                resolved_thread_id = int(raw_thread_id)
            except ValueError:
                logger.warning(
                    "Invalid TELEGRAM_THREAD_ID value %r; sending without thread_id.",
                    raw_thread_id,
                )
    if resolved_thread_id is not None:
        payload["message_thread_id"] = resolved_thread_id

    try:
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code == 200:
            logger.info("Telegram notification sent successfully.")
            return True
        else:
            logger.error(
                f"Telegram API request failed with status code {response.status_code}: {response.text}"
            )
            return False
    except requests.exceptions.RequestException as e:
        logger.error(f"Network error sending Telegram notification: {e}")
        return False
