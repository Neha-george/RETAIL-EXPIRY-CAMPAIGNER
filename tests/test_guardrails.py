"""Tests for Step 5: Guardrails, last-day floor, and max-1 reconsideration."""

from datetime import date

from src.agent.guardrails import build_safe_fallback_item, validate_item_decision
from src.config import compute_unit_floor_paise
from src.models import LLMItemDecision, ProductOfferSignal


def _make_signal(days_left: int = 1, allow_exc: bool = False, stock: int = 5) -> ProductOfferSignal:
    today = date(2026, 12, 16)
    cost = 11000
    floor = compute_unit_floor_paise(cost, days_left=days_left, allow_last_day_floor_exception=allow_exc)
    return ProductOfferSignal(
        product_id=1,
        product_name="Greek Yogurt 400g",
        category="Dairy",
        batch_id=2,
        batch_code="B-YOG-01",
        expiry_date=date(2026, 12, 16 + days_left),
        selling_days_left=days_left + 1,
        available_stock=stock,
        unit_price_paise=18000,
        unit_cost_paise=cost,
        unit_floor_paise=floor,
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


def test_guardrails_enforce_price_floor_and_last_day_exception() -> None:
    today = date(2026, 12, 16)
    sig_std = _make_signal(days_left=0, allow_exc=False)
    # 40% off 18000 = 10800 < 11550 (105% of 11000) -> blocked
    bad_dec = LLMItemDecision(
        product_id=1,
        batch_id=2,
        strategy="DISCOUNT",
        offer_value=40,
        quantity=1,
        valid_until=today,
        reason="Aggressive discount below standard floor.",
    )
    res = validate_item_decision(bad_dec, sig_std, today, 50, 50000)
    assert res.passed is False
    assert any("below floor" in e for e in res.errors)

    # With last-day exception enabled: 80% of 11000 = 8800, so 40% off (10800) passes!
    sig_exc = _make_signal(days_left=0, allow_exc=True)
    res_exc = validate_item_decision(bad_dec, sig_exc, today, 50, 50000)
    assert res_exc.passed is True
    assert res_exc.offer_cost_paise == 7200

    # Even with exception enabled, 55% off (8100 < 8800 and > 50% cap) is blocked!
    too_low = bad_dec.model_copy(update={"offer_value": 55})
    res_low = validate_item_decision(too_low, sig_exc, today, 50, 50000)
    assert res_low.passed is False


def test_guardrails_enforce_zero_budget_and_safe_fallback() -> None:
    today = date(2026, 12, 16)
    sig = _make_signal(days_left=1)
    disc = LLMItemDecision(
        product_id=1,
        batch_id=2,
        strategy="DISCOUNT",
        offer_value=15,
        quantity=1,
        valid_until=today,
        reason="Discount test with zero remaining budget.",
    )
    res = validate_item_decision(disc, sig, today, 50, remaining_budget_paise=0)
    assert res.passed is False
    assert any("exceeds remaining budget" in e for e in res.errors)

    fb, note = build_safe_fallback_item(sig, today, "Budget exhausted")
    assert fb.strategy == "NOTIFY"
    assert fb.offer_value == 0
    assert "Fallback to NOTIFY" in note
