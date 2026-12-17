"""Offline unit & integration tests for the real OpenAILLMClient via SDK mocking."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import openai
import pytest

from src.agent.orchestrator import run_core_campaign
from src.db.seed import DEFAULT_SEED_DATE
from src.llm.client import OpenAILLMClient
from src.models import CustomerSignalContext, LLMItemDecision, ParsedInstruction, ProductOfferSignal


def _fake_completion(content: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _sample_ctx() -> CustomerSignalContext:
    sig = ProductOfferSignal(
        product_id=1,
        product_name="Greek Yogurt 400g",
        category="Dairy",
        batch_id=2,
        batch_code="B-YOG-01",
        expiry_date=date(2026, 12, 17),
        selling_days_left=2,
        available_stock=8,
        unit_price_paise=18000,
        unit_cost_paise=11000,
        unit_floor_paise=11550,
        max_safe_discount_pct=35,
        units_sold_14d=8,
        heuristic_expected_normal_sales=1,
        at_risk_units=7,
        urgency_score=0.725,
        product_purchases_30d=2,
        product_recency_days=5,
        product_full_price_ratio=0.5,
        category_purchases_30d=2,
        product_affinity_score=0.7,
    )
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
        overall_full_price_ratio=0.25,
        heuristic_full_price_likelihood=0.4,
        past_discount_offers_30d=1,
        past_discount_purchases_30d=1,
        past_discount_ignores_30d=0,
        discount_redemption_rate=1.0,
        products=[sig],
    )


def test_openai_client_valid_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-offline-test-key-0000")
    mock_sdk = MagicMock()

    with patch("src.llm.client.OpenAI", return_value=mock_sdk):
        client = OpenAILLMClient()

    # 1. parse_instruction
    mock_sdk.chat.completions.create.return_value = _fake_completion(
        json.dumps({"priority_categories": ["Dairy"], "prefer_low_discount": True, "tone": "friendly"})
    )
    parsed = client.parse_instruction("Clear dairy first, keep discounts low")
    assert parsed.priority_categories == ["Dairy"]
    assert parsed.prefer_low_discount is True

    # 2. decide_batch
    ctx = _sample_ctx()
    mock_sdk.chat.completions.create.return_value = _fake_completion(
        json.dumps(
            {
                "decisions": [
                    {
                        "customer_id": 2,
                        "items": [
                            {
                                "product_id": 1,
                                "batch_id": 2,
                                "strategy": "DISCOUNT",
                                "offer_value": 15,
                                "quantity": 1,
                                "valid_until": "2026-12-16",
                                "reason": "Discount-sensitive buyer with at_risk=7 units.",
                            }
                        ],
                        "message_hook": "Fresh dairy pick for you:",
                    }
                ]
            }
        )
    )
    batch_resp = client.decide_batch(
        DEFAULT_SEED_DATE, 50000, 15, parsed, [ctx]
    )
    assert batch_resp.decisions[0].items[0].strategy == "DISCOUNT"

    # 3. reconsider_item
    mock_sdk.chat.completions.create.return_value = _fake_completion(
        json.dumps(
            {
                "product_id": 1,
                "batch_id": 2,
                "strategy": "NOTIFY",
                "offer_value": 0,
                "quantity": 1,
                "valid_until": "2026-12-16",
                "reason": "Switched to NOTIFY due to zero remaining budget.",
            }
        )
    )
    re_dec = client.reconsider_item(
        DEFAULT_SEED_DATE,
        ctx,
        batch_resp.decisions[0].items[0],
        ["budget exhausted"],
        0,
        8,
    )
    assert re_dec.strategy == "NOTIFY"


def test_openai_client_malformed_empty_and_type_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-offline-test-key-0000")
    mock_sdk = MagicMock()
    with patch("src.llm.client.OpenAI", return_value=mock_sdk):
        client = OpenAILLMClient()

    # Invalid JSON
    mock_sdk.chat.completions.create.return_value = _fake_completion("{bad json")
    with pytest.raises(json.JSONDecodeError):
        client._chat_json("sys", "usr")

    # Empty response
    mock_sdk.chat.completions.create.return_value = _fake_completion("")
    with pytest.raises(ValueError):
        client.parse_instruction("Clear dairy")

    # Incorrect types -> Pydantic ValidationError
    mock_sdk.chat.completions.create.return_value = _fake_completion(
        json.dumps({"decisions": "not-a-list"})
    )
    with pytest.raises(Exception):
        client.decide_batch(DEFAULT_SEED_DATE, 50000, 50, ParsedInstruction(), [_sample_ctx()])


def test_openai_client_transport_and_auth_errors_and_safe_fallback(
    monkeypatch: pytest.MonkeyPatch, seeded_conn
) -> None:
    monkeypatch.setenv("LLM_API_KEY", "sk-secret-do-not-leak-9999")
    mock_sdk = MagicMock()
    with patch("src.llm.client.OpenAI", return_value=mock_sdk):
        client = OpenAILLMClient()

    req = MagicMock()
    resp_401 = MagicMock(status_code=401, request=req)
    resp_429 = MagicMock(status_code=429, request=req)
    resp_500 = MagicMock(status_code=500, request=req)
    resp_400 = MagicMock(status_code=400, request=req)

    # Auth failure (no retry loop, secret not leaked in fallback)
    mock_sdk.chat.completions.create.side_effect = openai.AuthenticationError(
        "Invalid auth", response=resp_401, body=None
    )
    res = run_core_campaign(seeded_conn, DEFAULT_SEED_DATE, 50000, "Clear dairy", llm_client=client)
    assert res["instruction_applied"] is False
    logs = seeded_conn.execute(
        "SELECT payload_json FROM decision_logs WHERE run_id = ?", (res["run_id"],)
    ).fetchall()
    assert len(logs) > 0
    for r in logs:
        assert '"decision_source": "fallback"' in r["payload_json"]
        assert "sk-secret-do-not-leak-9999" not in r["payload_json"]

    # Timeout & RateLimit retry 3 times then raise RuntimeError
    with patch("src.llm.client.time.sleep", return_value=None):
        mock_sdk.chat.completions.create.reset_mock()
        mock_sdk.chat.completions.create.side_effect = openai.APITimeoutError(request=req)
        with pytest.raises(RuntimeError, match="failed after retries"):
            client._chat_json("sys", "usr")
        assert mock_sdk.chat.completions.create.call_count == 3

        mock_sdk.chat.completions.create.reset_mock()
        mock_sdk.chat.completions.create.side_effect = openai.RateLimitError(
            "Rate limit", response=resp_429, body=None
        )
        with pytest.raises(RuntimeError, match="failed after retries"):
            client._chat_json("sys", "usr")
        assert mock_sdk.chat.completions.create.call_count == 3

    # Server 500 retries 3 times then raises RuntimeError; BadRequest 400 raises immediately
    with patch("src.llm.client.time.sleep", return_value=None):
        mock_sdk.chat.completions.create.side_effect = openai.InternalServerError(
            "Server err", response=resp_500, body=None
        )
        with pytest.raises(RuntimeError, match="failed after retries"):
            client._chat_json("sys", "usr")

    mock_sdk.chat.completions.create.side_effect = openai.BadRequestError(
        "Unsupported format", response=resp_400, body=None
    )
    with pytest.raises(openai.BadRequestError):
        client._chat_json("sys", "usr")
