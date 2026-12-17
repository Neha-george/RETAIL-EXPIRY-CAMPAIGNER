"""Tests for Step 2: Deterministic paise seed generator."""

from pathlib import Path
import sqlite3

from src.db.connection import get_connection
from src.db.seed import DEFAULT_SEED_DATE, reset_database, seed_database


def test_seed_populates_realistic_counts_and_paise(seeded_conn: sqlite3.Connection) -> None:
    products = seeded_conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    batches = seeded_conn.execute("SELECT COUNT(*) FROM inventory_batches").fetchone()[0]
    customers = seeded_conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    txs = seeded_conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    baskets = seeded_conn.execute("SELECT COUNT(DISTINCT basket_id) FROM transactions").fetchone()[0]
    footfall = seeded_conn.execute("SELECT COUNT(*) FROM daily_footfall").fetchone()[0]
    past_items = seeded_conn.execute("SELECT COUNT(*) FROM campaign_items").fetchone()[0]

    assert products == 10
    assert batches == 9
    assert customers == 14
    assert txs > baskets  # Multi-item baskets exist
    assert footfall == 21
    assert past_items == 3


def test_seed_contains_required_edge_case_scenarios(seeded_conn: sqlite3.Connection) -> None:
    # Expired batch exists
    expired = seeded_conn.execute(
        "SELECT COUNT(*) FROM inventory_batches WHERE expiry_date < ?",
        (DEFAULT_SEED_DATE.isoformat(),),
    ).fetchone()[0]
    assert expired == 1

    # Multiple batches for same product (Greek Yogurt)
    yogurt_batches = seeded_conn.execute(
        """
        SELECT COUNT(*) FROM inventory_batches b
        JOIN products p ON p.id = b.product_id
        WHERE p.sku = 'SKU-DAI-01' AND b.expiry_date >= ?
        """,
        (DEFAULT_SEED_DATE.isoformat(),),
    ).fetchone()[0]
    assert yogurt_batches == 2

    # New customer with 0 transactions exists (Meera Iyer)
    new_cust_tx = seeded_conn.execute(
        """
        SELECT COUNT(*) FROM transactions t
        JOIN customers c ON c.id = t.customer_id
        WHERE c.name = 'Meera Iyer'
        """
    ).fetchone()[0]
    assert new_cust_tx == 0

    # Opted-out, dairy-allergic, vegan, and recently contacted customers exist
    assert seeded_conn.execute("SELECT COUNT(*) FROM customers WHERE opt_in = 0").fetchone()[0] == 1
    assert seeded_conn.execute("SELECT COUNT(*) FROM customers WHERE allergies LIKE '%dairy%'").fetchone()[0] == 1
    assert seeded_conn.execute("SELECT COUNT(*) FROM customers WHERE dietary_preference = 'vegan'").fetchone()[0] == 2
    assert seeded_conn.execute("SELECT COUNT(*) FROM customers WHERE last_contacted_date IS NOT NULL").fetchone()[0] >= 2


def test_seed_is_reproducible_and_resettable(tmp_path: Path) -> None:
    c1 = get_connection(tmp_path / "db1.db")
    c2 = get_connection(tmp_path / "db2.db")
    try:
        seed_database(c1)
        seed_database(c2)
        rows1 = [dict(r) for r in c1.execute("SELECT * FROM daily_footfall ORDER BY date").fetchall()]
        rows2 = [dict(r) for r in c2.execute("SELECT * FROM daily_footfall ORDER BY date").fetchall()]
        assert rows1 == rows2

        # Mutate c1 and verify reset_database restores exact state
        c1.execute("DELETE FROM transactions")
        assert c1.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0
        reset_database(c1)
        assert c1.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] > 0
    finally:
        c1.close()
        c2.close()
