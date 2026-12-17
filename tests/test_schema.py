"""Tests for Step 1: SQLite schema, constraints, rounding, and secret hygiene."""

import sqlite3
from pathlib import Path
import pytest

from src.config import (
    compute_discount_paise,
    compute_unit_floor_paise,
    format_inr,
    get_settings,
)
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
        table_names = [r["name"] for r in rows]
        expected = [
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
        ]
        assert len(table_names) == 10
        assert set(table_names) == set(expected)

        # Verify campaign_items per-product decision fields & transactions.basket_id
        ci_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(campaign_items)").fetchall()
        }
        assert {
            "product_id",
            "batch_id",
            "quantity",
            "strategy",
            "offer_value",
            "offer_cost_paise",
            "llm_reason",
            "final_decision_note",
            "guardrail_status",
        }.issubset(ci_cols)

        tx_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(transactions)").fetchall()
        }
        assert "basket_id" in tx_cols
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


def test_paise_floor_ceiling_and_half_up_discount() -> None:
    # Default last-day exception is disabled
    assert get_settings().allow_last_day_floor_exception is False
    # 101 * 105 = 10605 -> ceil(106.05) = 107 paise
    assert compute_unit_floor_paise(101, days_left=0, allow_last_day_floor_exception=False) == 107
    # With exception enabled on days_left == 0: 101 * 80 = 8080 -> ceil(80.80) = 81 paise
    assert compute_unit_floor_paise(101, days_left=0, allow_last_day_floor_exception=True) == 81
    # Half-up discount: 105 * 10% = 10.5 -> 11 paise; 104 * 10% = 10.4 -> 10 paise
    assert compute_discount_paise(105, 10) == 11
    assert compute_discount_paise(104, 10) == 10
    assert format_inr(18050) == "₹180.50"


def test_secret_hygiene() -> None:
    root = Path(__file__).resolve().parent.parent
    gitignore = (root / ".gitignore").read_text(encoding="utf-8")
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    assert ".env" in gitignore.splitlines()
    assert "your-api-key-here" in env_example
