"""Shared pytest fixtures for temporary seeded SQLite databases."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import pytest

from src.db.connection import get_connection
from src.db.seed import DEFAULT_SEED_DATE, seed_database


@pytest.fixture()
def seeded_conn(tmp_path: Path) -> sqlite3.Connection:
    """Provide a fresh, deterministically seeded SQLite connection."""
    db_file = tmp_path / "test_retail.db"
    conn = get_connection(db_file)
    seed_database(conn, base_date=DEFAULT_SEED_DATE)
    try:
        yield conn
    finally:
        conn.close()
