"""Tests for Step 6: Atomic lifecycle, all-or-nothing simulation, and dynamic decisions."""

from datetime import timedelta
import sqlite3
import pytest

from src.agent.lifecycle import (
    approve_campaign,
    expire_stale_reservations,
    reject_campaign,
    simulate_ignore,
    simulate_purchase,
)
from src.agent.orchestrator import run_core_campaign
from src.db.seed import DEFAULT_SEED_DATE
from tests.test_core_e2e import MockCoreLLMClient


def test_approve_purchase_and_double_execution_prevention(seeded_conn: sqlite3.Connection) -> None:
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        llm_client=MockCoreLLMClient(),
    )
    disc_camp = seeded_conn.execute(
        """
        SELECT c.id, c.customer_id, c.total_offer_cost_paise
        FROM campaigns c
        JOIN campaign_items ci ON ci.campaign_id = c.id
        WHERE c.run_id = ? AND ci.strategy = 'DISCOUNT'
        LIMIT 1
        """,
        (res["run_id"],),
    ).fetchone()
    assert disc_camp is not None
    cid = int(disc_camp["id"])

    approve_campaign(seeded_conn, cid, DEFAULT_SEED_DATE)
    # Double approval must fail
    with pytest.raises(ValueError, match="not 'proposed'"):
        approve_campaign(seeded_conn, cid, DEFAULT_SEED_DATE)

    # Purchase simulation inserts transaction, updates points, decrements stock, spends budget
    pts_before = seeded_conn.execute(
        "SELECT loyalty_points FROM customers WHERE id = ?", (disc_camp["customer_id"],)
    ).fetchone()[0]
    tx_before = seeded_conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    sim_res = simulate_purchase(seeded_conn, cid, DEFAULT_SEED_DATE)
    assert sim_res["status"] == "purchased"

    # Duplicate purchase must fail
    with pytest.raises(ValueError, match="not 'approved'"):
        simulate_purchase(seeded_conn, cid, DEFAULT_SEED_DATE)

    pts_after = seeded_conn.execute(
        "SELECT loyalty_points FROM customers WHERE id = ?", (disc_camp["customer_id"],)
    ).fetchone()[0]
    tx_after = seeded_conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    assert pts_after > pts_before
    assert tx_after > tx_before

    ledger = seeded_conn.execute(
        "SELECT * FROM daily_budget_ledger WHERE date = ?", (DEFAULT_SEED_DATE.isoformat(),)
    ).fetchone()
    assert ledger["spent_budget_paise"] == disc_camp["total_offer_cost_paise"]
    assert ledger["reserved_budget_paise"] == 0


def test_notify_checks_unreserved_stock_and_ignore_releases(seeded_conn: sqlite3.Connection) -> None:
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        llm_client=MockCoreLLMClient(),
    )
    notify_camp = seeded_conn.execute(
        """
        SELECT c.id, ci.batch_id
        FROM campaigns c
        JOIN campaign_items ci ON ci.campaign_id = c.id
        WHERE c.run_id = ? AND ci.strategy = 'NOTIFY' AND c.total_offer_cost_paise = 0
        LIMIT 1
        """,
        (res["run_id"],),
    ).fetchone()
    assert notify_camp is not None
    cid = int(notify_camp["id"])
    bid = int(notify_camp["batch_id"])

    approve_campaign(seeded_conn, cid, DEFAULT_SEED_DATE)
    # NOTIFY reserves 0 stock
    res_qty = seeded_conn.execute(
        "SELECT reserved_quantity FROM inventory_batches WHERE id = ?", (bid,)
    ).fetchone()[0]
    assert res_qty == 0

    # If batch stock drops to 0 before simulated purchase, NOTIFY purchase fails atomically
    seeded_conn.execute("UPDATE inventory_batches SET quantity = 0 WHERE id = ?", (bid,))
    with pytest.raises(ValueError, match="unreserved stock"):
        simulate_purchase(seeded_conn, cid, DEFAULT_SEED_DATE)


def test_ignore_and_stale_expiry_release_reservations(seeded_conn: sqlite3.Connection) -> None:
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        llm_client=MockCoreLLMClient(),
    )
    camps = seeded_conn.execute(
        """
        SELECT c.id, c.total_offer_cost_paise
        FROM campaigns c
        WHERE c.run_id = ? AND c.total_offer_cost_paise > 0
        LIMIT 2
        """,
        (res["run_id"],),
    ).fetchall()
    assert len(camps) >= 1

    c1 = int(camps[0]["id"])
    approve_campaign(seeded_conn, c1, DEFAULT_SEED_DATE)
    simulate_ignore(seeded_conn, c1)
    ledger = seeded_conn.execute(
        "SELECT reserved_budget_paise FROM daily_budget_ledger WHERE date = ?",
        (DEFAULT_SEED_DATE.isoformat(),),
    ).fetchone()
    assert ledger["reserved_budget_paise"] == 0

    # Stale expiration on next day
    if len(camps) >= 2:
        c2 = int(camps[1]["id"])
        approve_campaign(seeded_conn, c2, DEFAULT_SEED_DATE)
        expired_cnt = expire_stale_reservations(seeded_conn, DEFAULT_SEED_DATE + timedelta(days=1))
        assert expired_cnt == 1
        st = seeded_conn.execute("SELECT status FROM campaigns WHERE id = ?", (c2,)).fetchone()[0]
        assert st == "expired"


def test_same_customer_gets_different_decisions_when_budget_changes(seeded_conn: sqlite3.Connection) -> None:
    # With budget ₹500 -> price-sensitive customer #2 gets DISCOUNT
    res_high = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        llm_client=MockCoreLLMClient(),
    )
    strat_high = seeded_conn.execute(
        """
        SELECT ci.strategy FROM campaign_items ci
        JOIN campaigns c ON c.id = ci.campaign_id
        WHERE c.run_id = ? AND c.customer_id = 2
        LIMIT 1
        """,
        (res_high["run_id"],),
    ).fetchone()[0]
    assert strat_high == "DISCOUNT"

    # With budget ₹0 -> same customer #2 gets NOTIFY (never DISCOUNT)
    res_zero = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=0,
        llm_client=MockCoreLLMClient(),
    )
    strat_zero = seeded_conn.execute(
        """
        SELECT ci.strategy FROM campaign_items ci
        JOIN campaigns c ON c.id = ci.campaign_id
        WHERE c.run_id = ? AND c.customer_id = 2
        LIMIT 1
        """,
        (res_zero["run_id"],),
    ).fetchone()[0]
    assert strat_zero in ("NOTIFY", "NO_ACTION")
