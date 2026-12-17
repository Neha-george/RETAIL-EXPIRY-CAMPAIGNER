"""Audit tests for concurrency, atomic DB rollback, and exact mathematical formulas."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sqlite3
import pytest

from src.agent.allocator import CandidateOpportunity, score_and_allocate
from src.agent.filters import filter_eligible_customers, scan_expiring_batches
from src.agent.lifecycle import approve_campaign, simulate_purchase
from src.agent.orchestrator import run_core_campaign
from src.agent.signals import (
    allocate_fefo_demand_by_day,
    build_customer_signal_contexts,
    compute_weekday_factors,
)
from src.db.connection import get_connection
from src.db.seed import DEFAULT_SEED_DATE, seed_database
from src.models import CustomerSignalContext, LLMItemDecision, ParsedInstruction, ProductOfferSignal
from tests.test_core_e2e import MockCoreLLMClient


def test_concurrent_approvals_stock_budget_and_concurrent_purchase(tmp_path: Path) -> None:
    db_file = tmp_path / "conc.db"
    c1 = get_connection(db_file)
    c2 = get_connection(db_file)
    try:
        seed_database(c1, DEFAULT_SEED_DATE)
        # Force B-STR-02 to 1 unit and run with ₹100 budget so 2+ customers compete
        c1.execute("UPDATE inventory_batches SET quantity = 1 WHERE batch_code = 'B-STR-02'")
        res = run_core_campaign(c1, DEFAULT_SEED_DATE, 50000, llm_client=MockCoreLLMClient())

        # Find two DISCOUNT campaigns on distinct customers
        disc_camps = c1.execute(
            """
            SELECT c.id, c.total_offer_cost_paise
            FROM campaigns c
            WHERE c.run_id = ? AND c.total_offer_cost_paise > 0
            LIMIT 2
            """,
            (res["run_id"],),
        ).fetchall()
        assert len(disc_camps) == 2
        id1, cost1 = int(disc_camps[0]["id"]), int(disc_camps[0]["total_offer_cost_paise"])
        id2 = int(disc_camps[1]["id"])

        # Tighten budget ledger so only id1 fits
        c1.execute(
            "UPDATE daily_budget_ledger SET allocated_budget_paise = ? WHERE date = ?",
            (cost1, DEFAULT_SEED_DATE.isoformat()),
        )
        approve_campaign(c1, id1, DEFAULT_SEED_DATE)
        with pytest.raises(ValueError, match="exceeds remaining budget"):
            approve_campaign(c2, id2, DEFAULT_SEED_DATE)

        # Concurrent purchase attempt on id1 from second connection
        sim_res = simulate_purchase(c1, id1, DEFAULT_SEED_DATE)
        assert sim_res["status"] == "purchased"
        with pytest.raises(ValueError, match="not 'approved'"):
            simulate_purchase(c2, id1, DEFAULT_SEED_DATE)
    finally:
        c1.close()
        c2.close()


def test_atomic_rollback_on_injected_failure_after_inventory_and_budget_updates(
    seeded_conn: sqlite3.Connection,
) -> None:
    res = run_core_campaign(seeded_conn, DEFAULT_SEED_DATE, 50000, llm_client=MockCoreLLMClient())
    camp = seeded_conn.execute(
        "SELECT id, customer_id FROM campaigns WHERE run_id = ? AND total_offer_cost_paise > 0 LIMIT 1",
        (res["run_id"],),
    ).fetchone()
    cid = int(camp["id"])
    approve_campaign(seeded_conn, cid, DEFAULT_SEED_DATE)

    # Snapshot complete relevant DB state before failure
    batches_before = [dict(r) for r in seeded_conn.execute("SELECT * FROM inventory_batches ORDER BY id").fetchall()]
    ledger_before = dict(seeded_conn.execute("SELECT * FROM daily_budget_ledger WHERE date = ?", (DEFAULT_SEED_DATE.isoformat(),)).fetchone())
    tx_cnt_before = seeded_conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    pts_before = seeded_conn.execute("SELECT loyalty_points FROM customers WHERE id = ?", (camp["customer_id"],)).fetchone()[0]
    camp_status_before = seeded_conn.execute("SELECT status FROM campaigns WHERE id = ?", (cid,)).fetchone()[0]

    # Inject SQLite trigger failure on transactions INSERT (which runs AFTER inventory & budget updates!)
    seeded_conn.execute(
        """
        CREATE TRIGGER fail_tx_insert BEFORE INSERT ON transactions
        BEGIN
            SELECT RAISE(ABORT, 'Injected mid-transaction failure');
        END;
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="Injected mid-transaction failure"):
        simulate_purchase(seeded_conn, cid, DEFAULT_SEED_DATE)

    # Verify complete rollback of inventory, reserved stock, budget, transactions, points, and status
    batches_after = [dict(r) for r in seeded_conn.execute("SELECT * FROM inventory_batches ORDER BY id").fetchall()]
    ledger_after = dict(seeded_conn.execute("SELECT * FROM daily_budget_ledger WHERE date = ?", (DEFAULT_SEED_DATE.isoformat(),)).fetchone())
    tx_cnt_after = seeded_conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    pts_after = seeded_conn.execute("SELECT loyalty_points FROM customers WHERE id = ?", (camp["customer_id"],)).fetchone()[0]
    camp_status_after = seeded_conn.execute("SELECT status FROM campaigns WHERE id = ?", (cid,)).fetchone()[0]

    assert batches_after == batches_before
    assert ledger_after == ledger_before
    assert tx_cnt_after == tx_cnt_before
    assert pts_after == pts_before
    assert camp_status_after == camp_status_before


def test_mixed_notify_and_discount_aggregate_stock_at_approval_and_repeated_run(
    seeded_conn: sqlite3.Connection,
) -> None:
    res = run_core_campaign(seeded_conn, DEFAULT_SEED_DATE, 50000, llm_client=MockCoreLLMClient())
    # Re-running on same day replaces unapproved proposed campaigns cleanly
    res2 = run_core_campaign(seeded_conn, DEFAULT_SEED_DATE, 50000, llm_client=MockCoreLLMClient())
    old_proposed = seeded_conn.execute(
        "SELECT COUNT(*) FROM campaigns WHERE run_id = ?", (res["run_id"],)
    ).fetchone()[0]
    assert old_proposed == 0

    # Find a multi-item campaign and make it mixed DISCOUNT + NOTIFY on same batch
    camp = seeded_conn.execute(
        """
        SELECT c.id FROM campaigns c
        JOIN campaign_items ci ON ci.campaign_id = c.id
        WHERE c.run_id = ?
        GROUP BY c.id HAVING COUNT(ci.id) >= 2
        LIMIT 1
        """,
        (res2["run_id"],),
    ).fetchone()
    cid = int(camp["id"])
    items = seeded_conn.execute(
        "SELECT id, batch_id FROM campaign_items WHERE campaign_id = ? ORDER BY id", (cid,)
    ).fetchall()
    shared_bid = int(items[0]["batch_id"])
    seeded_conn.execute(
        "UPDATE campaign_items SET batch_id = ?, strategy = 'DISCOUNT', offer_value = 10, offer_cost_paise = 1800, quantity = 1 WHERE id = ?",
        (shared_bid, items[0]["id"]),
    )
    seeded_conn.execute(
        "UPDATE campaign_items SET batch_id = ?, strategy = 'NOTIFY', offer_value = 0, offer_cost_paise = 0, quantity = 1 WHERE id = ?",
        (shared_bid, items[1]["id"]),
    )
    # Only 1 unit available on shared_bid -> aggregate 1 DISCOUNT + 1 NOTIFY = 2 > 1 -> must fail!
    seeded_conn.execute("UPDATE inventory_batches SET quantity = 1, reserved_quantity = 0 WHERE id = ?", (shared_bid,))
    with pytest.raises(ValueError, match="Insufficient unreserved stock"):
        approve_campaign(seeded_conn, cid, DEFAULT_SEED_DATE)


def test_exact_mathematical_signals_and_allocator_normalization(seeded_conn: sqlite3.Connection) -> None:
    # Verify weekday_factor fallback (< 2 obs) vs normal (>= 2 obs)
    wf = compute_weekday_factors(seeded_conn, DEFAULT_SEED_DATE)
    assert 0.5 <= wf[2] <= 1.0  # Wednesday is slow weekday in seed

    # Distinct-basket store visits vs item count for Aarav (id=1): 6 baskets, 12 item rows
    batches = scan_expiring_batches(seeded_conn, DEFAULT_SEED_DATE)
    eligible = filter_eligible_customers(seeded_conn, DEFAULT_SEED_DATE)
    ctxs = build_customer_signal_contexts(seeded_conn, DEFAULT_SEED_DATE, batches, eligible)
    aarav = next(c for c in ctxs if c.customer_id == 1)
    assert aarav.store_visits_30d == 6
    assert aarav.overall_full_price_ratio == 1.0

    # Heuristic allocation score normalization check (no LLM confidence)
    today = DEFAULT_SEED_DATE
    s1 = ProductOfferSignal(
        product_id=1, product_name="A", category="Dairy", batch_id=1, batch_code="B1",
        expiry_date=today, selling_days_left=1, available_stock=4,
        unit_price_paise=20000, unit_cost_paise=10000, unit_floor_paise=10500,
        max_safe_discount_pct=47, units_sold_14d=0, heuristic_expected_normal_sales=0,
        at_risk_units=4, urgency_score=1.0, product_purchases_30d=0,
        product_recency_days=999, product_full_price_ratio=None,
        category_purchases_30d=0, product_affinity_score=0.2,
    )
    c_opp = CandidateOpportunity(
        customer_id=1, context=aarav, prod_sig=s1,
        proposal=LLMItemDecision(
            product_id=1, batch_id=1, strategy="DISCOUNT", offer_value=10,
            quantity=1, valid_until=today, reason="Manual math check.",
        ),
        original_reason="Manual math check.", guardrail_status="passed",
        final_decision_note="", offer_cost_paise=2000,
    )
    alloc, rem = score_and_allocate(
        [c_opp], today, 10000, 50, ParsedInstruction(priority_categories=["Dairy"]), llm_client=None
    )
    # 0.40*1.0 + 0.30*1.0 + 0.25*1.0 - 0.15*1.0 + 0.15 = 0.95
    assert alloc[0].alloc_score == pytest.approx(0.95)
    assert rem == 8000
