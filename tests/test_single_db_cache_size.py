"""SQLite's page cache per pooled connection: BALER_SQLITE_CACHE_MB sets it (default 64 MB)."""

from baler.single.db import Pool


def _cache_kb(pool):
    with pool.connection() as conn:
        return -conn.execute("PRAGMA cache_size").fetchone()[0]


def test_default_is_64_mb(tmp_path, monkeypatch):
    monkeypatch.delenv("BALER_SQLITE_CACHE_MB", raising=False)
    assert _cache_kb(Pool(tmp_path / "a.db")) == 64 * 1024


def test_env_sets_each_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("BALER_SQLITE_CACHE_MB", "16")
    pool = Pool(tmp_path / "b.db")
    assert _cache_kb(pool) == 16 * 1024


def test_floor_of_one_mb(tmp_path, monkeypatch):
    monkeypatch.setenv("BALER_SQLITE_CACHE_MB", "0")
    assert _cache_kb(Pool(tmp_path / "c.db")) == 1024
