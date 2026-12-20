"""Configuration and logging helpers for the standalone stock news poller."""

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

POLLER_DIR = Path(__file__).resolve().parent
REPO_ROOT_DIR = POLLER_DIR.parent

# Default watchlist mapping canonical tickers to case-insensitive regex patterns.
# Ambiguous 3-letter tickers that collide with common Polish words (e.g. "ale")
# rely on company-name patterns here and uppercase/bracketed ticker matching in
# TickerExtractor so Polish prose does not trigger false positives.
WATCHLIST_PATTERNS: dict[str, list[str]] = {
    "CDR": [r"\bCDR\b", r"CD\s*Projekt(?:\s*RED)?", r"\bCDPROJEKT\b"],
    "PKO": [
        r"\bPKO\b",
        r"PKO\s*BP",
        r"PKO\s+Bank\s+Polski",
        r"Powszechna\s+Kasa\s+Oszczędności",
    ],
    "KGH": [r"\bKGH\b", r"\bKGHM\b", r"KGHM\s+Polska\s+Miedź"],
    "PKN": [r"\bPKN\b", r"PKN\s+Orlen", r"\bORLEN\b"],
    "LPP": [r"\bLPP\b"],
    "ALE": [r"Allegro(?:\.eu)?"],
    "PEO": [r"\bPEO\b", r"Bank\s+Pekao", r"\bPEKAO\b"],
    "PZU": [r"\bPZU\b", r"Powszechny\s+Zakład\s+Ubezpieczeń"],
    "DNP": [r"\bDNP\b", r"Dino\s+Polska", r"\bDINOPL\b"],
    "SPL": [r"\bSPL\b", r"Santander\s+Bank\s+Polska"],
    "KTY": [r"\bKTY\b", r"Grupa\s+Kęty"],
    "KRU": [r"\bKRU\b", r"KRUK\s+S\.?A\.?"],
    "MBK": [r"\bMBK\b", r"\bmBank\b"],
    "ALR": [r"\bALR\b", r"Alior\s+Bank"],
    "BDX": [r"\bBDX\b", r"\bBudimex\b"],
    "PGE": [r"\bPGE\b", r"Polska\s+Grupa\s+Energetyczna"],
    "OPL": [r"\bOPL\b", r"Orange\s+Polska"],
    "CPS": [r"\bCPS\b", r"Cyfrowy\s+Polsat"],
    "JSW": [r"\bJSW\b", r"Jastrzębska\s+Spółka\s+Węglowa"],
    "XTB": [r"\bXTB\b"],
    "11B": [r"\b11B\b", r"11\s*bit\s*studios", r"\b11BIT\b"],
    "AAPL": [r"\bAAPL\b", r"\bApple\s+Inc\.?\b"],
    "MSFT": [r"\bMSFT\b", r"\bMicrosoft\b"],
    "NVDA": [r"\bNVDA\b", r"\bNvidia\b"],
}


@dataclass(frozen=True)
class PollerConfig:
    """Runtime settings for the async stock news poller."""

    database_url: str
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_thread_id: int | None = None
    poll_interval_seconds: int = 30
    request_timeout_seconds: float = 10.0
    max_concurrent_feeds: int = 8
    log_level: str = "INFO"
    watchlist_patterns: dict[str, list[str]] = field(
        default_factory=lambda: {k: list(v) for k, v in WATCHLIST_PATTERNS.items()}
    )


def build_database_url() -> str:
    """Resolve DATABASE_URL or construct one from POSTGRES_* environment variables."""
    direct_url = os.getenv("DATABASE_URL", "").strip()
    if direct_url:
        return direct_url

    user = os.getenv("POSTGRES_USER", "").strip()
    password = os.getenv("POSTGRES_PASSWORD", "").strip()
    host = os.getenv("POSTGRES_HOST", "localhost").strip() or "localhost"
    port = os.getenv("POSTGRES_PORT", "5432").strip() or "5432"
    database = os.getenv("POSTGRES_DB", "").strip()

    if all([user, password, database]):
        return (
            f"postgresql://{quote_plus(user)}:{quote_plus(password)}"
            f"@{host}:{port}/{quote_plus(database)}"
        )

    raise ValueError(
        "Database configuration missing: set DATABASE_URL or "
        "POSTGRES_USER, POSTGRES_PASSWORD, and POSTGRES_DB."
    )


def parse_optional_int(raw_value: str | None, var_name: str) -> int | None:
    """Parse an optional integer environment variable."""
    if raw_value is None or not raw_value.strip():
        return None
    try:
        return int(raw_value.strip())
    except ValueError as exc:
        raise ValueError(
            f"Environment variable {var_name} must be an integer, got: {raw_value!r}"
        ) from exc


def parse_positive_int(raw_value: str | None, default: int, var_name: str) -> int:
    """Parse a positive integer environment variable with a default."""
    if raw_value is None or not raw_value.strip():
        return default
    try:
        parsed = int(raw_value.strip())
    except ValueError as exc:
        raise ValueError(
            f"Environment variable {var_name} must be an integer, got: {raw_value!r}"
        ) from exc
    if parsed <= 0:
        raise ValueError(f"Environment variable {var_name} must be > 0, got: {parsed}")
    return parsed


def parse_positive_float(raw_value: str | None, default: float, var_name: str) -> float:
    """Parse a positive float environment variable with a default."""
    if raw_value is None or not raw_value.strip():
        return default
    try:
        parsed = float(raw_value.strip())
    except ValueError as exc:
        raise ValueError(
            f"Environment variable {var_name} must be a float, got: {raw_value!r}"
        ) from exc
    if parsed <= 0:
        raise ValueError(f"Environment variable {var_name} must be > 0, got: {parsed}")
    return parsed


def load_env_files(env_path: Path | None = None) -> None:
    """Load poller/.env first (if present) and fall back to repository root .env."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
        return

    local_env = POLLER_DIR / ".env"
    if local_env.is_file():
        load_dotenv(dotenv_path=local_env, override=False)

    root_env = REPO_ROOT_DIR / ".env"
    if root_env.is_file():
        load_dotenv(dotenv_path=root_env, override=False)


def load_config(env_path: Path | None = None) -> PollerConfig:
    """Load and validate poller configuration from environment variables."""
    load_env_files(env_path=env_path)

    database_url = build_database_url()
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or None
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip() or None
    thread_id = parse_optional_int(
        os.getenv("TELEGRAM_THREAD_ID"), "TELEGRAM_THREAD_ID"
    )
    poll_interval = parse_positive_int(
        os.getenv("POLL_INTERVAL_SECONDS"), 30, "POLL_INTERVAL_SECONDS"
    )
    request_timeout = parse_positive_float(
        os.getenv("REQUEST_TIMEOUT_SECONDS"), 10.0, "REQUEST_TIMEOUT_SECONDS"
    )
    max_concurrent = parse_positive_int(
        os.getenv("MAX_CONCURRENT_FEEDS"), 8, "MAX_CONCURRENT_FEEDS"
    )
    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

    return PollerConfig(
        database_url=database_url,
        telegram_bot_token=bot_token,
        telegram_chat_id=chat_id,
        telegram_thread_id=thread_id,
        poll_interval_seconds=poll_interval,
        request_timeout_seconds=request_timeout,
        max_concurrent_feeds=max_concurrent,
        log_level=log_level,
    )


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging in a clean format matching repository conventions."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
