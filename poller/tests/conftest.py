"""Pytest configuration for the standalone poller test suite."""

import importlib.util
from pathlib import Path
import sys

POLLER_DIR = Path(__file__).resolve().parent.parent
if str(POLLER_DIR) not in sys.path:
    sys.path.insert(0, str(POLLER_DIR))

_REQUIRED_DEPS = ("psycopg", "psycopg_pool", "httpx", "feedparser")


def pytest_ignore_collect(collection_path: Path) -> bool:
    """Skip poller tests when running from the root venv without poller dependencies."""
    if collection_path.suffix == ".py" and collection_path.name.startswith("test_"):
        return any(importlib.util.find_spec(dep) is None for dep in _REQUIRED_DEPS)
    return False
