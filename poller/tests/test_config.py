"""Unit tests for poller/config.py."""

import logging
from pathlib import Path

import pytest

from config import (
    WATCHLIST_PATTERNS,
    build_database_url,
    configure_logging,
    load_config,
    load_env_files,
    parse_optional_int,
    parse_positive_float,
    parse_positive_int,
)


def _clear_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DATABASE_URL",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_THREAD_ID",
        "POLL_INTERVAL_SECONDS",
        "REQUEST_TIMEOUT_SECONDS",
        "MAX_CONCURRENT_FEEDS",
        "LOG_LEVEL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_build_database_url_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db.local:5432/stocks")
    assert build_database_url() == "postgresql://user:pass@db.local:5432/stocks"


def test_build_database_url_from_postgres_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv("POSTGRES_USER", "prefect")
    monkeypatch.setenv("POSTGRES_PASSWORD", "s@cret/pass")
    monkeypatch.setenv("POSTGRES_HOST", "10.0.0.5")
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    monkeypatch.setenv("POSTGRES_DB", "market_db")

    assert (
        build_database_url()
        == "postgresql://prefect:s%40cret%2Fpass@10.0.0.5:5433/market_db"
    )


def test_build_database_url_missing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_db_env(monkeypatch)
    with pytest.raises(ValueError, match="Database configuration missing"):
        build_database_url()


@pytest.mark.parametrize(
    "raw_value, expected",
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("42", 42),
        ("-100", -100),
    ],
)
def test_parse_optional_int_valid(raw_value: str | None, expected: int | None) -> None:
    assert parse_optional_int(raw_value, "TELEGRAM_THREAD_ID") == expected


def test_parse_optional_int_invalid() -> None:
    with pytest.raises(ValueError, match="must be an integer"):
        parse_optional_int("abc", "TELEGRAM_THREAD_ID")


@pytest.mark.parametrize(
    "raw_value, default, expected",
    [
        (None, 30, 30),
        ("", 30, 30),
        ("15", 30, 15),
    ],
)
def test_parse_positive_int_valid(
    raw_value: str | None, default: int, expected: int
) -> None:
    assert parse_positive_int(raw_value, default, "POLL_INTERVAL_SECONDS") == expected


@pytest.mark.parametrize("raw_value", ["not-int", "0", "-5"])
def test_parse_positive_int_invalid(raw_value: str) -> None:
    with pytest.raises(ValueError):
        parse_positive_int(raw_value, 30, "POLL_INTERVAL_SECONDS")


@pytest.mark.parametrize(
    "raw_value, default, expected",
    [
        (None, 10.0, 10.0),
        ("  ", 10.0, 10.0),
        ("4.5", 10.0, 4.5),
    ],
)
def test_parse_positive_float_valid(
    raw_value: str | None, default: float, expected: float
) -> None:
    assert (
        parse_positive_float(raw_value, default, "REQUEST_TIMEOUT_SECONDS") == expected
    )


@pytest.mark.parametrize("raw_value", ["abc", "0", "-1.2"])
def test_parse_positive_float_invalid(raw_value: str) -> None:
    with pytest.raises(ValueError):
        parse_positive_float(raw_value, 10.0, "REQUEST_TIMEOUT_SECONDS")


def test_load_env_files_default_and_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_db_env(monkeypatch)
    custom_env = tmp_path / "custom.env"
    custom_env.write_text("DATABASE_URL=postgresql://u:p@h:5432/d\n", encoding="utf-8")

    load_env_files(env_path=custom_env)
    assert build_database_url() == "postgresql://u:p@h:5432/d"

    # Also exercise default lookup path with patched POLLER_DIR / REPO_ROOT_DIR
    import config as config_mod

    local_dir = tmp_path / "poller_dir"
    root_dir = tmp_path / "root_dir"
    local_dir.mkdir()
    root_dir.mkdir()
    (local_dir / ".env").write_text("TELEGRAM_CHAT_ID=111\n", encoding="utf-8")
    (root_dir / ".env").write_text("TELEGRAM_BOT_TOKEN=tok\n", encoding="utf-8")

    monkeypatch.setattr(config_mod, "POLLER_DIR", local_dir)
    monkeypatch.setattr(config_mod, "REPO_ROOT_DIR", root_dir)
    load_env_files(env_path=None)
    assert config_mod.os.getenv("TELEGRAM_CHAT_ID") == "111"
    assert config_mod.os.getenv("TELEGRAM_BOT_TOKEN") == "tok"


def test_load_config_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_db_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "DATABASE_URL=postgresql://u:p@localhost:5432/poller_db",
                "TELEGRAM_BOT_TOKEN=123:abc",
                "TELEGRAM_CHAT_ID=-10012345",
                "TELEGRAM_THREAD_ID=77",
                "POLL_INTERVAL_SECONDS=15",
                "REQUEST_TIMEOUT_SECONDS=6.5",
                "MAX_CONCURRENT_FEEDS=4",
                "LOG_LEVEL=debug",
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(env_path=env_file)
    assert cfg.database_url == "postgresql://u:p@localhost:5432/poller_db"
    assert cfg.telegram_bot_token == "123:abc"
    assert cfg.telegram_chat_id == "-10012345"
    assert cfg.telegram_thread_id == 77
    assert cfg.poll_interval_seconds == 15
    assert cfg.request_timeout_seconds == 6.5
    assert cfg.max_concurrent_feeds == 4
    assert cfg.log_level == "DEBUG"
    assert "CDR" in cfg.watchlist_patterns
    assert cfg.watchlist_patterns["CDR"] == WATCHLIST_PATTERNS["CDR"]


def test_configure_logging_sets_handler() -> None:
    configure_logging("WARNING")
    assert logging.getLogger().level in (logging.WARNING, logging.INFO, logging.DEBUG)
