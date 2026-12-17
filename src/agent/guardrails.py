"""Deterministic guardrails and safe NOTIFY/NO_ACTION fallback."""

from __future__ import annotations

from datetime import date

from src.config import compute_discount_paise, get_settings
from src.models import GuardrailResult, LLMItemDecision, ProductOfferSignal


def validate_item_decision(
    item: LLMItemDecision,
    prod_sig: ProductOfferSignal,
    today: date,
    effective_max_discount: int,
    remaining_budget_paise: int,
    available_stock_override: int | None = None,
) -> GuardrailResult:
    """Validate a single per-product LLM decision against all hard safety & budget rules."""
    settings = get_settings()
    errors: list[str] = []

    if item.product_id != prod_sig.product_id:
        errors.append(f"product_id mismatch: {item.product_id} != {prod_sig.product_id}")
    if item.batch_id != prod_sig.batch_id:
        errors.append(f"batch_id mismatch: {item.batch_id} != {prod_sig.batch_id}")

    if item.strategy not in ("NO_ACTION", "NOTIFY", "DISCOUNT"):
        errors.append(f"unsupported core strategy: {item.strategy}")

    if item.valid_until != today:
        errors.append(f"valid_until {item.valid_until} must equal today {today}")
    if item.valid_until > prod_sig.expiry_date:
        errors.append(f"valid_until {item.valid_until} exceeds expiry {prod_sig.expiry_date}")

    avail = available_stock_override if available_stock_override is not None else prod_sig.available_stock
    if item.strategy in ("NOTIFY", "DISCOUNT"):
        if item.quantity < 1 or item.quantity > avail:
            errors.append(f"quantity {item.quantity} exceeds available stock {avail}")

    offer_cost_paise = 0
    if item.strategy in ("NO_ACTION", "NOTIFY"):
        if item.offer_value != 0:
            errors.append(f"{item.strategy} must have offer_value=0, got {item.offer_value}")
    elif item.strategy == "DISCOUNT":
        cap = min(settings.max_discount_pct, effective_max_discount)
        if item.offer_value < 1 or item.offer_value > cap:
            errors.append(f"discount {item.offer_value}% outside allowed range 1..{cap}%")

        total_price = prod_sig.unit_price_paise * item.quantity
        offer_cost_paise = compute_discount_paise(total_price, item.offer_value)
        total_floor = prod_sig.unit_floor_paise * item.quantity
        if total_price - offer_cost_paise < total_floor:
            errors.append(
                f"net price {total_price - offer_cost_paise}p below floor {total_floor}p"
            )
        if offer_cost_paise > remaining_budget_paise:
            errors.append(
                f"offer_cost {offer_cost_paise}p exceeds remaining budget {remaining_budget_paise}p"
            )

    return GuardrailResult(
        passed=len(errors) == 0,
        status="passed" if not errors else "blocked",
        errors=errors,
        offer_cost_paise=offer_cost_paise if not errors else 0,
    )


def build_safe_fallback_item(
    prod_sig: ProductOfferSignal,
    today: date,
    note: str,
    available_stock_override: int | None = None,
) -> tuple[LLMItemDecision, str]:
    """Return a validated NOTIFY or NO_ACTION fallback item + final_decision_note."""
    avail = available_stock_override if available_stock_override is not None else prod_sig.available_stock
    strat = "NOTIFY" if (avail >= 1 and prod_sig.urgency_score >= 0.50) else "NO_ACTION"
    dec = LLMItemDecision(
        product_id=prod_sig.product_id,
        batch_id=prod_sig.batch_id,
        strategy=strat,
        offer_value=0,
        quantity=1,
        valid_until=today,
        reason=f"Safe fallback {strat} (urgency={prod_sig.urgency_score}, at_risk={prod_sig.at_risk_units}).",
    )
    return dec, f"Fallback to {strat}: {note}"
