"""Tests for Step 1: SQLite schema, constraints, and config helpers."""

import sqlite3
from pathlib import Path
import pytest

from src.config import format_inr
from src.db.connection import get_connection, transaction
from src.db.schema import init_db


def test_init_db_creates_all_10_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    conn = get_connection(db_file)
    try:
        init_db(conn)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        table_names = {r["name"] for r in rows}
        expected = {
            "products",
            "inventory_batches",
            "customers",
            "transactions",
            "daily_footfall",
            "daily_budget_ledger",
            "campaign_runs",
            "campaigns",
            "campaign_items",
            "decision_logs",
        }
        assert table_names == expected
    finally:
        conn.close()


def test_constraints_and_atomic_rollback(tmp_path: Path) -> None:
    db_file = tmp_path / "constraints.db"
    conn = get_connection(db_file)
    try:
        init_db(conn)
        with transaction(conn, immediate=True):
            conn.execute(
                "INSERT INTO products (sku, name, category, price_paise, cost_paise, dietary_type) "
                "VALUES ('SKU1', 'Yogurt', 'Dairy', 18000, 11000, 'veg')"
            )
        # Violating reserved_quantity <= quantity must fail and rollback
        with pytest.raises(sqlite3.IntegrityError):
            with transaction(conn, immediate=True):
                conn.execute(
                    "INSERT INTO inventory_batches (product_id, batch_code, quantity, reserved_quantity, expiry_date, received_date) "
                    "VALUES (1, 'B1', 5, 6, '2026-12-20', '2026-12-15')"
                )
        count = conn.execute("SELECT COUNT(*) FROM inventory_batches").fetchone()[0]
        assert count == 0
    finally:
        conn.close()


def test_format_inr() -> None:
    assert format_inr(0) == "₹0.00"
    assert format_inr(18050) == "₹180.50"
    assert format_inr(25) == "₹0.25"
    assert format_inr(-500) == "-₹5.00"
