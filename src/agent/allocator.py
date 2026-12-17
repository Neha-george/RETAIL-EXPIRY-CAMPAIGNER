"""Simple heuristic budget & stock allocator with max-1 LLM reconsideration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from src.agent.guardrails import build_safe_fallback_item, validate_item_decision
from src.llm.client import LLMClientProtocol
from src.models import (
    CustomerSignalContext,
    GuardrailStatus,
    LLMItemDecision,
    ParsedInstruction,
    ProductOfferSignal,
)


@dataclass
class CandidateOpportunity:
    """One (customer, product, batch) decision candidate entering allocation."""

    customer_id: int
    context: CustomerSignalContext
    prod_sig: ProductOfferSignal
    proposal: LLMItemDecision
    original_reason: str
    guardrail_status: GuardrailStatus
    final_decision_note: str
    offer_cost_paise: int
    reconsidered: bool = False
    decision_source: str = "llm"
    alloc_score: float = 0.0


def score_and_allocate(
    candidates: list[CandidateOpportunity],
    today: date,
    remaining_budget_paise: int,
    effective_max_discount: int,
    parsed_instruction: ParsedInstruction,
    llm_client: LLMClientProtocol | None = None,
) -> tuple[list[CandidateOpportunity], int]:
    """Sort candidates by simple heuristic score and allocate budget & stock.

    - Does NOT use LLM confidence.
    - Guarantees at most 1 LLM reconsideration per opportunity across guardrails + allocator.
    - NOTIFY checks unreserved stock >= 1 but does NOT reserve stock.
    """
    if not candidates:
        return [], remaining_budget_paise

    max_at_risk_cost = max(
        1, max(c.prod_sig.at_risk_units * c.prod_sig.unit_cost_paise for c in candidates)
    )
    max_margin_at_risk = max(
        1,
        max(
            c.prod_sig.at_risk_units
            * max(0, c.prod_sig.unit_price_paise - c.prod_sig.unit_cost_paise)
            for c in candidates
        ),
    )
    max_offer_cost = max(1, max(c.offer_cost_paise for c in candidates))
    prio_cats = {cat.lower() for cat in parsed_instruction.priority_categories}

    for c in candidates:
        at_risk_cost = c.prod_sig.at_risk_units * c.prod_sig.unit_cost_paise
        margin_at_risk = c.prod_sig.at_risk_units * max(
            0, c.prod_sig.unit_price_paise - c.prod_sig.unit_cost_paise
        )
        boost = 0.15 if c.prod_sig.category.lower() in prio_cats else 0.0
        c.alloc_score = round(
            0.40 * c.prod_sig.urgency_score
            + 0.30 * (at_risk_cost / max_at_risk_cost)
            + 0.25 * (margin_at_risk / max_margin_at_risk)
            - 0.15 * (c.offer_cost_paise / max_offer_cost)
            + boost,
            4,
        )

    candidates.sort(
        key=lambda c: (c.alloc_score, c.prod_sig.urgency_score, -c.customer_id),
        reverse=True,
    )

    budget_left = remaining_budget_paise
    stock_left: dict[int, int] = {
        c.prod_sig.batch_id: c.prod_sig.available_stock for c in candidates
    }

    for c in candidates:
        bid = c.prod_sig.batch_id
        avail = stock_left[bid]

        if c.proposal.strategy == "NO_ACTION":
            c.offer_cost_paise = 0
            continue

        if c.proposal.strategy == "NOTIFY":
            if avail < 1:
                fb, note = build_safe_fallback_item(
                    c.prod_sig, today, "Insufficient stock for NOTIFY", available_stock_override=0
                )
                c.proposal = fb
                c.guardrail_status = "fallback"
                c.final_decision_note = note
            c.offer_cost_paise = 0
            continue

        # DISCOUNT strategy: check stock & budget
        if avail >= c.proposal.quantity and c.offer_cost_paise <= budget_left:
            budget_left -= c.offer_cost_paise
            stock_left[bid] -= c.proposal.quantity
            continue

        # Infeasible during allocation: max 1 reconsideration if not already used
        infeasible_reasons: list[str] = []
        if avail < c.proposal.quantity:
            infeasible_reasons.append(f"need {c.proposal.quantity} units, only {avail} left")
        if c.offer_cost_paise > budget_left:
            infeasible_reasons.append(f"cost {c.offer_cost_paise}p > remaining budget {budget_left}p")

        if not c.reconsidered and llm_client is not None:
            c.reconsidered = True
            try:
                re_dec = llm_client.reconsider_item(
                    today=today,
                    customer_context=c.context,
                    original_item=c.proposal,
                    errors=infeasible_reasons,
                    remaining_budget_paise=budget_left,
                    available_stock=avail,
                )
                gres = validate_item_decision(
                    re_dec,
                    c.prod_sig,
                    today=today,
                    effective_max_discount=effective_max_discount,
                    remaining_budget_paise=budget_left,
                    available_stock_override=avail,
                )
                if gres.passed:
                    c.proposal = re_dec
                    c.offer_cost_paise = gres.offer_cost_paise
                    c.guardrail_status = "reconsidered_passed"
                    c.final_decision_note = (
                        f"Reconsidered by LLM ({'; '.join(infeasible_reasons)})"
                    )
                    if re_dec.strategy == "DISCOUNT":
                        budget_left -= gres.offer_cost_paise
                        stock_left[bid] -= re_dec.quantity
                    continue
                infeasible_reasons.extend(gres.errors)
            except Exception as exc:
                infeasible_reasons.append(f"reconsider error: {type(exc).__name__}")

        # Fallback (guaranteed termination)
        fb, note = build_safe_fallback_item(
            c.prod_sig,
            today,
            "; ".join(infeasible_reasons),
            available_stock_override=avail,
        )
        c.proposal = fb
        c.offer_cost_paise = 0
        c.guardrail_status = "fallback"
        c.decision_source = "fallback"
        c.final_decision_note = note

    return candidates, budget_left
