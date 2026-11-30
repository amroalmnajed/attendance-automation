"""Unit tests for attendance/cache.py SQLite cache backend and TTL handling."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from attendance.cache import CacheBackend, CacheEntry


def test_cache_set_and_get_with_ttl_succeeds(tmp_path: Path) -> None:
    """Verify TTL entries stored with UTC timestamps are readable before expiry."""
    cache = CacheBackend(cache_path=str(tmp_path / "cache.db"))
    cache.set("k1", {"name": "Ahmed"}, cache_type="roster", ttl_seconds=60)

    assert cache.get("k1", cache_type="roster") == {"name": "Ahmed"}
    assert cache.get("k1", cache_type="default") is None


def test_cache_expired_entry_returns_none_and_cleans_up(tmp_path: Path) -> None:
    """Verify expired TTL entries return None on get and are purged by cleanup_expired."""
    cache = CacheBackend(cache_path=str(tmp_path / "cache.db"))
    cache.set("expired_key", "old", cache_type="default", ttl_seconds=60)

    session = cache._get_session()
    try:
        entry = session.query(CacheEntry).filter(CacheEntry.cache_key == "expired_key").one()
        entry.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        session.commit()
    finally:
        session.close()

    assert cache.get("expired_key", cache_type="default") is None
    assert cache.cleanup_expired() == 1
