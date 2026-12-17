"""Pydantic schemas for instructions, signals, LLM outputs, and guardrails."""

from __future__ import annotations

from datetime import date
from typing import Literal
from pydantic import BaseModel, Field

CoreStrategyType = Literal["NO_ACTION", "NOTIFY", "DISCOUNT"]
StrategyType = Literal[
    "NO_ACTION",
    "NOTIFY",
    "DISCOUNT",
    "LOYALTY_POINTS",
    "BUNDLE",
    "WEEKDAY_OFFER",
]

GuardrailStatus = Literal[
    "passed",
    "reconsidered_passed",
    "fallback",
    "blocked",
]


class ParsedInstruction(BaseModel):
    """Structured representation of the manager's plain-English guidance."""

    priority_categories: list[str] = Field(default_factory=list)
    priority_tags: list[str] = Field(default_factory=list)
    max_discount_override: int | None = Field(default=None, ge=0, le=50)
    prefer_low_discount: bool = False
    tone: Literal["friendly", "urgent", "vip"] = "friendly"
    ignored_unsafe_clauses: list[str] = Field(default_factory=list)


class ProductOfferSignal(BaseModel):
    """Per-product signals computed deterministically for a matched customer."""

    product_id: int
    product_name: str
    category: str
    batch_id: int
    batch_code: str
    expiry_date: date
    selling_days_left: int
    available_stock: int
    unit_price_paise: int
    unit_cost_paise: int
    unit_floor_paise: int
    max_safe_discount_pct: int

    # Day-by-day FEFO demand & urgency (heuristic estimates explicitly labelled)
    units_sold_14d: int
    heuristic_expected_normal_sales: int
    at_risk_units: int
    urgency_score: float = Field(ge=0.0, le=1.0)

    # Product & category affinity for this customer
    product_purchases_30d: int
    product_recency_days: int
    product_full_price_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    category_purchases_30d: int
    product_affinity_score: float = Field(ge=0.0, le=1.0)


class CustomerSignalContext(BaseModel):
    """Customer-level context sent to LLM (IDs only, no PII)."""

    customer_id: int
    loyalty_tier: str
    loyalty_points: int
    usual_shopping_day: int
    is_today_slow_weekday: bool
    matches_usual_day: bool

    # Store-visit & historical discount redemption (None = unknown)
    store_visits_30d: int
    store_recency_days: int
    is_new_customer: bool
    overall_full_price_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    heuristic_full_price_likelihood: float = Field(ge=0.0, le=1.0)
    past_discount_offers_30d: int
    past_discount_purchases_30d: int
    past_discount_ignores_30d: int
    discount_redemption_rate: float | None = Field(default=None, ge=0.0, le=1.0)

    products: list[ProductOfferSignal] = Field(default_factory=list)


class LLMItemDecision(BaseModel):
    """LLM decision for a single product/batch within a customer's campaign."""

    product_id: int
    batch_id: int
    strategy: StrategyType
    offer_value: int = Field(default=0, ge=0)
    quantity: int = Field(default=1, ge=1)
    valid_until: date
    reason: str = Field(min_length=10)


class LLMCustomerDecision(BaseModel):
    """LLM response for one customer (per-product decisions + 1 combined hook)."""

    customer_id: int
    items: list[LLMItemDecision] = Field(min_length=1)
    message_hook: str = Field(min_length=5)


class LLMBatchResponse(BaseModel):
    """Top-level JSON schema returned by the LLM for a batch of customers."""

    decisions: list[LLMCustomerDecision] = Field(default_factory=list)


class GuardrailResult(BaseModel):
    """Outcome of deterministic guardrail checks on a single product offer."""

    passed: bool
    status: GuardrailStatus
    errors: list[str] = Field(default_factory=list)
    offer_cost_paise: int = 0
