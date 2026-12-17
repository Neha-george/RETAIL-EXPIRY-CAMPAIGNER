"""Remaining high-priority audit checks (1-7)."""

from datetime import timedelta
from pathlib import Path
import sqlite3
import pytest
from streamlit.testing.v1 import AppTest

from src.agent.allocator import CandidateOpportunity, score_and_allocate
from src.agent.guardrails import validate_item_decision
from src.agent.lifecycle import approve_campaign, reject_campaign, simulate_ignore, simulate_purchase
from src.agent.orchestrator import run_core_campaign
from src.db.connection import get_connection
from src.db.seed import DEFAULT_SEED_DATE
from src.models import (
    CustomerSignalContext,
    LLMBatchResponse,
    LLMCustomerDecision,
    LLMItemDecision,
    ParsedInstruction,
    ProductOfferSignal,
)
from tests.test_allocator import ReconsiderMockLLM
from tests.test_core_e2e import MockCoreLLMClient


def _sample_sig(avail: int = 5) -> ProductOfferSignal:
    return ProductOfferSignal(
        product_id=1,
        product_name="Greek Yogurt 400g",
        category="Dairy",
        batch_id=2,
        batch_code="B-YOG-01",
        expiry_date=DEFAULT_SEED_DATE + timedelta(days=1),
        selling_days_left=2,
        available_stock=avail,
        unit_price_paise=18000,
        unit_cost_paise=11000,
        unit_floor_paise=11550,
        max_safe_discount_pct=35,
        units_sold_14d=8,
        heuristic_expected_normal_sales=1,
        at_risk_units=avail,
        urgency_score=0.75,
        product_purchases_30d=2,
        product_recency_days=5,
        product_full_price_ratio=0.5,
        category_purchases_30d=2,
        product_affinity_score=0.7,
    )


def _sample_ctx(sig: ProductOfferSignal) -> CustomerSignalContext:
    return CustomerSignalContext(
        customer_id=2,
        loyalty_tier="silver",
        loyalty_points=240,
        usual_shopping_day=2,
        is_today_slow_weekday=True,
        matches_usual_day=True,
        store_visits_30d=4,
        store_recency_days=3,
        is_new_customer=False,
        overall_full_price_ratio=0.2,
        heuristic_full_price_likelihood=0.35,
        past_discount_offers_30d=1,
        past_discount_purchases_30d=1,
        past_discount_ignores_30d=0,
        discount_redemption_rate=1.0,
        products=[sig],
    )


def test_1_successful_reconsideration_to_valid_discount() -> None:
    sig = _sample_sig(avail=5)
    ctx = _sample_ctx(sig)
    cand = CandidateOpportunity(
        customer_id=2,
        context=ctx,
        prod_sig=sig,
        proposal=LLMItemDecision(
            product_id=1,
            batch_id=2,
            strategy="DISCOUNT",
            offer_value=20,
            quantity=1,
            valid_until=DEFAULT_SEED_DATE,
            reason="Initial 20% discount (3600p) exceeds 2000p budget.",
        ),
        original_reason="Initial 20% discount.",
        guardrail_status="passed",
        final_decision_note="",
        offer_cost_paise=3600,
    )
    llm = ReconsiderMockLLM(fail_reconsider=False)
    alloc, budget_left = score_and_allocate(
        [cand], DEFAULT_SEED_DATE, 2000, 50, ParsedInstruction(), llm_client=llm
    )
    assert llm.reconsider_calls == 1
    assert alloc[0].proposal.strategy == "DISCOUNT"
    assert alloc[0].proposal.offer_value == 10
    assert alloc[0].guardrail_status == "reconsidered_passed"
    assert budget_left == 200  # 2000 - 1800


def test_2_duplicate_product_id_in_llm_response(seeded_conn: sqlite3.Connection) -> None:
    class DupProdLLM(MockCoreLLMClient):
        def decide_batch(self, today, remaining_budget_paise, effective_max_discount, parsed_instruction, contexts):
            ctx = contexts[0]
            p = ctx.products[0]
            return LLMBatchResponse(
                decisions=[
                    LLMCustomerDecision(
                        customer_id=ctx.customer_id,
                        items=[
                            LLMItemDecision(
                                product_id=p.product_id, batch_id=p.batch_id,
                                strategy="NOTIFY", offer_value=0, quantity=1,
                                valid_until=today, reason="First duplicate product entry.",
                            ),
                            LLMItemDecision(
                                product_id=p.product_id, batch_id=p.batch_id,
                                strategy="NOTIFY", offer_value=0, quantity=1,
                                valid_until=today, reason="Second duplicate product entry.",
                            ),
                        ],
                        message_hook="Duplicate product test:",
                    )
                ]
            )

    res = run_core_campaign(seeded_conn, DEFAULT_SEED_DATE, 50000, llm_client=DupProdLLM())
    logs = seeded_conn.execute(
        "SELECT payload_json FROM decision_logs WHERE run_id = ?", (res["run_id"],)
    ).fetchall()
    assert all('"decision_source": "fallback"' in r["payload_json"] for r in logs)


def test_3_and_4_invalid_date_guardrail_and_notify_zero_stock() -> None:
    sig = _sample_sig(avail=5)
    bad_date = LLMItemDecision(
        product_id=1, batch_id=2, strategy="NOTIFY", offer_value=0, quantity=1,
        valid_until=DEFAULT_SEED_DATE + timedelta(days=2),
        reason="Future valid_until violating same-day and expiry rules.",
    )
    gres = validate_item_decision(bad_date, sig, DEFAULT_SEED_DATE, 50, 50000)
    assert gres.passed is False
    assert any("must equal today" in e for e in gres.errors)

    # NOTIFY with 0 available stock falls back to NO_ACTION
    zero_sig = _sample_sig(avail=0)
    zero_ctx = _sample_ctx(zero_sig)
    cand = CandidateOpportunity(
        customer_id=2, context=zero_ctx, prod_sig=zero_sig,
        proposal=LLMItemDecision(
            product_id=1, batch_id=2, strategy="NOTIFY", offer_value=0, quantity=1,
            valid_until=DEFAULT_SEED_DATE, reason="Notify on zero stock.",
        ),
        original_reason="Notify on zero stock.",
        guardrail_status="passed", final_decision_note="", offer_cost_paise=0,
    )
    alloc, _ = score_and_allocate([cand], DEFAULT_SEED_DATE, 50000, 50, ParsedInstruction(), None)
    assert alloc[0].proposal.strategy == "NO_ACTION"
    assert alloc[0].guardrail_status == "fallback"


def test_5_invalid_campaign_state_transitions(seeded_conn: sqlite3.Connection) -> None:
    res = run_core_campaign(seeded_conn, DEFAULT_SEED_DATE, 50000, llm_client=MockCoreLLMClient())
    camp_id = int(
        seeded_conn.execute(
            "SELECT id FROM campaigns WHERE run_id = ? AND total_offer_cost_paise > 0 LIMIT 1",
            (res["run_id"],),
        ).fetchone()[0]
    )
    # Ignore proposed -> invalid
    with pytest.raises(ValueError, match="not 'approved'"):
        simulate_ignore(seeded_conn, camp_id)

    # Reject, then try approve/purchase/reject again -> all invalid
    reject_campaign(seeded_conn, camp_id)
    with pytest.raises(ValueError, match="not 'proposed'"):
        approve_campaign(seeded_conn, camp_id, DEFAULT_SEED_DATE)
    with pytest.raises(ValueError, match="not 'approved'"):
        simulate_purchase(seeded_conn, camp_id, DEFAULT_SEED_DATE)
    with pytest.raises(ValueError, match="not 'proposed'"):
        reject_campaign(seeded_conn, camp_id)


def test_6_and_7_ui_failed_approval_purchase_and_empty_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "ui_err.db"
    monkeypatch.setenv("RETAIL_DB_PATH", str(db_file))
    monkeypatch.setenv("LLM_API_KEY", "")

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    at = AppTest.from_file(app_path, default_timeout=15)
    at.run()

    # Run agent, then deplete all inventory before clicking Approve -> UI shows error cleanly
    next(b for b in at.sidebar.button if b.label == "Run Campaign Agent").click().run()
    conn = get_connection(db_file)
    try:
        conn.execute("UPDATE inventory_batches SET quantity = 0, reserved_quantity = 0")
    finally:
        conn.close()

    approve_btns = [b for b in at.button if b.label == "Approve"]
    assert len(approve_btns) >= 1
    approve_btns[0].click().run()
    assert not at.exception
    assert len(at.error) >= 1

    # Empty inventory run -> 0 campaigns, clean UI state
    next(b for b in at.sidebar.button if b.label == "Run Campaign Agent").click().run()
    assert not at.exception
    assert any("0 customer campaigns" in s.value for s in at.sidebar.success)
