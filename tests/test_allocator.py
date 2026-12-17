"""Tests for Step 5: Heuristic allocator, max-1 reconsideration, and zero budget."""

from datetime import date
import sqlite3

from src.agent.allocator import CandidateOpportunity, score_and_allocate
from src.agent.orchestrator import run_core_campaign
from src.db.seed import DEFAULT_SEED_DATE
from src.models import CustomerSignalContext, LLMItemDecision, ParsedInstruction, ProductOfferSignal


class ReconsiderMockLLM:
    """Mock LLM tracking reconsideration call counts."""

    def __init__(self, fail_reconsider: bool = False) -> None:
        self.reconsider_calls = 0
        self.fail_reconsider = fail_reconsider

    def parse_instruction(self, text: str) -> ParsedInstruction:
        return ParsedInstruction()

    def decide_batch(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError

    def reconsider_item(self, today, customer_context, original_item, errors, remaining_budget_paise, available_stock):
        self.reconsider_calls += 1
        if self.fail_reconsider:
            return original_item  # Still infeasible -> must terminate via fallback
        return LLMItemDecision(
            product_id=original_item.product_id,
            batch_id=original_item.batch_id,
            strategy="NOTIFY" if remaining_budget_paise == 0 else "DISCOUNT",
            offer_value=0 if remaining_budget_paise == 0 else 10,
            quantity=1,
            valid_until=today,
            reason="Reconsidered offer within remaining budget and stock.",
        )


def test_allocator_max_one_reconsideration_and_termination() -> None:
    today = date(2026, 12, 16)
    sig = ProductOfferSignal(
        product_id=1,
        product_name="Greek Yogurt 400g",
        category="Dairy",
        batch_id=2,
        batch_code="B-YOG-01",
        expiry_date=date(2026, 12, 17),
        selling_days_left=2,
        available_stock=5,
        unit_price_paise=18000,
        unit_cost_paise=11000,
        unit_floor_paise=11550,
        max_safe_discount_pct=35,
        units_sold_14d=8,
        heuristic_expected_normal_sales=1,
        at_risk_units=4,
        urgency_score=0.75,
        product_purchases_30d=2,
        product_recency_days=5,
        product_full_price_ratio=0.5,
        category_purchases_30d=2,
        product_affinity_score=0.7,
    )
    ctx = CustomerSignalContext(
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
            valid_until=today,
            reason="Initial 20% discount proposal.",
        ),
        original_reason="Initial 20% discount proposal.",
        guardrail_status="passed",
        final_decision_note="",
        offer_cost_paise=3600,
        reconsidered=False,
    )

    llm = ReconsiderMockLLM(fail_reconsider=True)
    allocated, budget_left = score_and_allocate(
        [cand],
        today=today,
        remaining_budget_paise=0,
        effective_max_discount=50,
        parsed_instruction=ParsedInstruction(),
        llm_client=llm,
    )
    assert llm.reconsider_calls == 1
    assert allocated[0].proposal.strategy == "NOTIFY"
    assert allocated[0].guardrail_status == "fallback"
    assert budget_left == 0


def test_zero_budget_run_produces_zero_cost_only(seeded_conn: sqlite3.Connection) -> None:
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=0,
        instruction_text="",
        llm_client=None,
    )
    costs = seeded_conn.execute(
        "SELECT COALESCE(SUM(total_offer_cost_paise), 0) FROM campaigns WHERE run_id = ?",
        (res["run_id"],),
    ).fetchone()[0]
    assert costs == 0
