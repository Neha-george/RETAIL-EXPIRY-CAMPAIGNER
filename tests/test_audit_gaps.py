"""Targeted audit tests covering remaining boundary, calculation, and error paths."""

from datetime import date, timedelta
from unittest.mock import MagicMock, patch
import sqlite3
import pytest

from src.agent.filters import filter_eligible_customers, scan_expiring_batches
from src.agent.lifecycle import approve_campaign, reject_campaign, simulate_ignore
from src.agent.orchestrator import run_core_campaign
from src.agent.signals import allocate_fefo_demand_by_day, build_customer_signal_contexts
from src.db.seed import DEFAULT_SEED_DATE
from src.llm.client import OpenAILLMClient
from src.models import LLMBatchResponse, LLMCustomerDecision, LLMItemDecision, ParsedInstruction
from tests.test_core_e2e import MockCoreLLMClient


def test_fefo_day_by_day_does_not_allocate_post_expiry_demand(seeded_conn: sqlite3.Connection) -> None:
    # Controlled fixture: SKU-DAI-01 has B-YOG-01 (exp +1d, 8 units) and B-YOG-02 (exp +3d, 10 units)
    # Set 14d sales = 28 -> base_daily_rate = 2.0/day; flat weekday_factors = 1.0
    seeded_conn.execute("DELETE FROM transactions WHERE product_id = 1")
    for i in range(14):
        d = (DEFAULT_SEED_DATE - timedelta(days=i)).isoformat()
        seeded_conn.execute(
            "INSERT INTO transactions (basket_id, customer_id, product_id, quantity, unit_price_paise, discount_applied_paise, tx_date, weekday) "
            "VALUES (?, 1, 1, 2, 18000, 0, ?, 0)",
            (f"BSK-CTRL-{i}", d),
        )
    batches = [
        b for b in scan_expiring_batches(seeded_conn, DEFAULT_SEED_DATE) if b["batch_code"] in ("B-YOG-01", "B-YOG-02")
    ]
    wf = {wd: 1.0 for wd in range(7)}
    exp = allocate_fefo_demand_by_day(seeded_conn, batches, DEFAULT_SEED_DATE, wf)
    # Days 0, 1 (2 days * 2.0 = 4.0) -> all 4.0 go to B-YOG-01 (stock 8)
    # Days 2, 3 (2 days * 2.0 = 4.0) -> B-YOG-01 is expired, so all 4.0 go to B-YOG-02!
    by_code = {b["batch_code"]: exp[int(b["batch_id"])] for b in batches}
    assert by_code["B-YOG-01"] == pytest.approx(4.0)
    assert by_code["B-YOG-02"] == pytest.approx(4.0)


def test_discount_redemption_zero_vs_unknown_and_cooldown_boundary(seeded_conn: sqlite3.Connection) -> None:
    # Customer 13 (Karan) has 1 ignored DISCOUNT -> rate = 0.0 (not None)
    # Customer 8 (Vikram) contacted 1d ago -> excluded; move to 3d ago -> included!
    seeded_conn.execute(
        "UPDATE customers SET last_contacted_date = ? WHERE id = 8",
        ((DEFAULT_SEED_DATE - timedelta(days=3)).isoformat(),),
    )
    batches = scan_expiring_batches(seeded_conn, DEFAULT_SEED_DATE)
    eligible = filter_eligible_customers(seeded_conn, DEFAULT_SEED_DATE)
    assert any(c["id"] == 8 for c in eligible)

    ctxs = build_customer_signal_contexts(seeded_conn, DEFAULT_SEED_DATE, batches, eligible)
    karan = next(c for c in ctxs if c.customer_id == 13)
    assert karan.past_discount_offers_30d == 1
    assert karan.discount_redemption_rate == 0.0


def test_no_action_only_cannot_be_approved_and_negative_cost_avoided_honest(seeded_conn: sqlite3.Connection) -> None:
    class HighDiscAndNoActionLLM(MockCoreLLMClient):
        def decide_batch(self, today, remaining_budget_paise, effective_max_discount, parsed_instruction, contexts):
            decisions = []
            for idx, ctx in enumerate(contexts):
                items = []
                for p in ctx.products:
                    if idx == 0:
                        items.append(
                            LLMItemDecision(
                                product_id=p.product_id,
                                batch_id=p.batch_id,
                                strategy="NO_ACTION",
                                offer_value=0,
                                quantity=1,
                                valid_until=today,
                                reason="No action needed for this customer.",
                            )
                        )
                    else:
                        # 30% > 25% baseline -> negative cost avoided
                        items.append(
                            LLMItemDecision(
                                product_id=p.product_id,
                                batch_id=p.batch_id,
                                strategy="DISCOUNT",
                                offer_value=min(30, p.max_safe_discount_pct),
                                quantity=1,
                                valid_until=today,
                                reason="30% discount to test honest negative cost avoided.",
                            )
                        )
                decisions.append(
                    LLMCustomerDecision(
                        customer_id=ctx.customer_id,
                        items=items,
                        message_hook="Today's offers:",
                    )
                )
            return LLMBatchResponse(decisions=decisions)

    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=200000,
        llm_client=HighDiscAndNoActionLLM(),
    )
    assert res["estimated_cost_avoided_paise"] < 0  # Reported honestly, not clamped to 0

    no_act_camp = seeded_conn.execute(
        """
        SELECT c.id FROM campaigns c
        WHERE c.run_id = ? AND c.total_offer_cost_paise = 0
          AND NOT EXISTS (SELECT 1 FROM campaign_items ci WHERE ci.campaign_id = c.id AND ci.strategy != 'NO_ACTION')
        LIMIT 1
        """,
        (res["run_id"],),
    ).fetchone()
    assert no_act_camp is not None
    with pytest.raises(ValueError, match="NO_ACTION-only"):
        approve_campaign(seeded_conn, int(no_act_camp["id"]), DEFAULT_SEED_DATE)


def test_reject_logs_audit_and_openai_client_missing_key(monkeypatch: pytest.MonkeyPatch, seeded_conn: sqlite3.Connection) -> None:
    monkeypatch.setenv("LLM_API_KEY", "your-api-key-here")
    with pytest.raises(ValueError, match="missing or placeholder"):
        OpenAILLMClient()

    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        llm_client=MockCoreLLMClient(),
    )
    camp = seeded_conn.execute(
        "SELECT id FROM campaigns WHERE run_id = ? AND total_offer_cost_paise > 0 LIMIT 1",
        (res["run_id"],),
    ).fetchone()
    reject_campaign(seeded_conn, int(camp["id"]))
    log = seeded_conn.execute(
        "SELECT stage FROM decision_logs WHERE campaign_id = ? ORDER BY id DESC LIMIT 1",
        (camp["id"],),
    ).fetchone()
    assert log["stage"] == "reject"
