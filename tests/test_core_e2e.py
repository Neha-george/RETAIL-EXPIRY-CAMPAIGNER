"""Tests for Step 3: Thin core E2E pipeline, FEFO demand, signals, and parser."""

from datetime import date, timedelta
import sqlite3
import pytest

from src.agent.filters import filter_eligible_customers, scan_expiring_batches
from src.agent.orchestrator import run_core_campaign
from src.agent.parser import parse_manager_instruction
from src.agent.signals import build_customer_signal_contexts
from src.db.seed import DEFAULT_SEED_DATE
from src.models import (
    CustomerSignalContext,
    LLMBatchResponse,
    LLMCustomerDecision,
    LLMItemDecision,
    ParsedInstruction,
)


class MockCoreLLMClient:
    """Deterministic mock LLM client for offline E2E core tests."""

    def __init__(self, fail_parse: bool = False) -> None:
        self.fail_parse = fail_parse
        self.saw_pii = False

    def parse_instruction(self, instruction_text: str) -> ParsedInstruction:
        if self.fail_parse:
            raise ValueError("Simulated invalid JSON from LLM")
        return ParsedInstruction(
            priority_categories=["Dairy"],
            prefer_low_discount=True,
            tone="friendly",
        )

    def decide_batch(
        self,
        today: date,
        remaining_budget_paise: int,
        effective_max_discount: int,
        parsed_instruction: ParsedInstruction,
        contexts: list[CustomerSignalContext],
    ) -> LLMBatchResponse:
        decisions: list[LLMCustomerDecision] = []
        for ctx in contexts:
            items: list[LLMItemDecision] = []
            for p in ctx.products:
                if ctx.heuristic_full_price_likelihood >= 0.70:
                    strat, val = "NOTIFY", 0
                elif p.at_risk_units > 0 and remaining_budget_paise > 0:
                    strat, val = "DISCOUNT", min(15, effective_max_discount, p.max_safe_discount_pct)
                else:
                    strat, val = "NO_ACTION", 0
                items.append(
                    LLMItemDecision(
                        product_id=p.product_id,
                        batch_id=p.batch_id,
                        strategy=strat,
                        offer_value=val,
                        quantity=1,
                        valid_until=today,
                        reason=f"Mock decision {strat} based on urgency={p.urgency_score} and fp={ctx.heuristic_full_price_likelihood}.",
                    )
                )
            decisions.append(
                LLMCustomerDecision(
                    customer_id=ctx.customer_id,
                    items=items,
                    message_hook="Special freshness update for your basket today:",
                )
            )
        return LLMBatchResponse(decisions=decisions)

    def reconsider_item(self, *args, **kwargs):  # pragma: no cover - used in Step 5
        raise NotImplementedError


def test_filters_and_fefo_demand_allocation(seeded_conn: sqlite3.Connection) -> None:
    batches = scan_expiring_batches(seeded_conn, DEFAULT_SEED_DATE)
    batch_codes = [b["batch_code"] for b in batches]
    # Expired batch B-YOG-EXP and far-future B-COK-30 must be excluded
    assert "B-YOG-EXP" not in batch_codes
    assert "B-COK-30" not in batch_codes
    # B-YOG-01 must appear before B-YOG-02 (FEFO)
    assert batch_codes.index("B-YOG-01") < batch_codes.index("B-YOG-02")

    eligible = filter_eligible_customers(seeded_conn, DEFAULT_SEED_DATE)
    names = {c["name"] for c in eligible}
    assert "Kabir Joshi" not in names  # opted out
    assert "Vikram Patel" not in names  # contacted 1 day ago (< 3d cooldown)

    contexts = build_customer_signal_contexts(seeded_conn, DEFAULT_SEED_DATE, batches, eligible)
    by_id = {c.customer_id: c for c in contexts}

    # New customer Meera Iyer (id=4) has unknown discount_redemption_rate & overall_full_price_ratio
    meera = by_id[4]
    assert meera.is_new_customer is True
    assert meera.discount_redemption_rate is None
    assert meera.overall_full_price_ratio is None

    # Priya (id=2) has 1 completed purchased DISCOUNT -> 1.0 redemption rate
    priya = by_id[2]
    assert priya.discount_redemption_rate == 1.0


def test_parser_failure_marks_not_applied() -> None:
    parsed, applied = parse_manager_instruction("Clear dairy first", MockCoreLLMClient(fail_parse=True))
    assert applied is False
    assert parsed == ParsedInstruction()


def test_core_e2e_run_and_forward_only_date(seeded_conn: sqlite3.Connection) -> None:
    mock_llm = MockCoreLLMClient()
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        instruction_text="Clear dairy first, keep discounts low",
        llm_client=mock_llm,
    )
    assert res["instruction_applied"] is True
    assert res["campaigns_created"] >= 5

    # Verify combined message & per-product items persisted
    rows = seeded_conn.execute(
        "SELECT c.id, c.message_draft, COUNT(ci.id) AS item_cnt "
        "FROM campaigns c JOIN campaign_items ci ON ci.campaign_id = c.id "
        "WHERE c.run_id = ? "
        "GROUP BY c.id",
        (res["run_id"],),
    ).fetchall()
    assert any(r["item_cnt"] > 1 for r in rows)  # Multi-product customer combined
    assert all("₹" in r["message_draft"] for r in rows if r["message_draft"])

    # Forward-only date check
    with pytest.raises(ValueError, match="earlier than last run date"):
        run_core_campaign(
            seeded_conn,
            today=DEFAULT_SEED_DATE - timedelta(days=1),
            budget_input_paise=50000,
            llm_client=mock_llm,
        )


def test_llm_id_validation_and_source_distinction(seeded_conn: sqlite3.Connection) -> None:
    class BadIDsLLMClient(MockCoreLLMClient):
        def decide_batch(self, today, remaining_budget_paise, effective_max_discount, parsed_instruction, contexts):
            decisions = []
            for idx, ctx in enumerate(contexts):
                p = ctx.products[0]
                if idx == 0:
                    # Invented batch_id + missing remaining products
                    decisions.append(
                        LLMCustomerDecision(
                            customer_id=ctx.customer_id,
                            items=[
                                LLMItemDecision(
                                    product_id=p.product_id,
                                    batch_id=999999,
                                    strategy="DISCOUNT",
                                    offer_value=10,
                                    quantity=1,
                                    valid_until=today,
                                    reason="Invented batch_id test decision.",
                                )
                            ],
                            message_hook="Freshness update:",
                        )
                    )
                elif idx == 1:
                    # Duplicate customer_id
                    for _ in range(2):
                        decisions.append(
                            LLMCustomerDecision(
                                customer_id=ctx.customer_id,
                                items=[
                                    LLMItemDecision(
                                        product_id=p2.product_id,
                                        batch_id=p2.batch_id,
                                        strategy="NOTIFY",
                                        offer_value=0,
                                        quantity=1,
                                        valid_until=today,
                                        reason="Duplicate customer_id test decision.",
                                    )
                                    for p2 in ctx.products
                                ],
                                message_hook="Freshness update:",
                            )
                        )
                # idx >= 2 omitted -> missing customer_id
            # Also add invented customer_id
            decisions.append(
                LLMCustomerDecision(
                    customer_id=888888,
                    items=[
                        LLMItemDecision(
                            product_id=1,
                            batch_id=1,
                            strategy="NOTIFY",
                            offer_value=0,
                            quantity=1,
                            valid_until=today,
                            reason="Invented customer_id test decision.",
                        )
                    ],
                    message_hook="Freshness update:",
                )
            )
            return LLMBatchResponse(decisions=decisions)

    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        llm_client=BadIDsLLMClient(),
    )
    logs = seeded_conn.execute(
        "SELECT payload_json FROM decision_logs WHERE run_id = ?", (res["run_id"],)
    ).fetchall()
    assert len(logs) > 0
    for r in logs:
        assert '"decision_source": "fallback"' in r["payload_json"]
        assert '"guardrail_status": "fallback"' in r["payload_json"]

