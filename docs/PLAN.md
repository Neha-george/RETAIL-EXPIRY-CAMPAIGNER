# Retail Expiry Campaigner — Architecture & Implementation Plan

> **Source of Truth**: The Official Cymonic Problem Statement (`Retail Expiry Campaigner`).
> **Currency & Rounding**: All monetary math uses **integer paise** (`100 paise = ₹1.00`) with half-up integer rounding `(total_price_paise * pct + 50) // 100`.
> **Core Scope First**: Core flow prioritizes `NO_ACTION`, `NOTIFY`, and `DISCOUNT` with same-day validity (`valid_until = today`). Extended strategies (`LOYALTY_POINTS`, `BUNDLE`, `WEEKDAY_OFFER`) are optional and deferred until the complete core workflow passes all tests.

---

## 1. Problem, Users & Success Measures

Local retail stores lose margin to perishable spoilage (especially on slow weekdays) and blanket discounts that subsidize full-price buyers while exhausting limited daily promotional budgets.

- **Success Measures**:
  - Dynamic LLM reasoning over labeled signals & heuristic estimates (judging whether an incentive creates an **extra purchase**, never hardcoded `if/else` strategy selection).
  - Quantity-aware integer-paise math, FEFO demand allocation, atomic DB invariants, and full audit logs.
  - Deterministic offline `pytest` suite + opt-in live LLM contextual appropriateness test (`@pytest.mark.real_llm`).

---

## 2. Traceability Table (Official Statement -> Feature -> File -> Test -> Demo)

| Official Statement Requirement | Implemented Feature | Target File(s) | Test Coverage | Demo Step |
| :--- | :--- | :--- | :--- | :--- |
| **UI**: Clean, functional Streamlit | 3-tab Streamlit app (Dashboard, Campaign Generator, History) | `app.py`, `src/ui/*.py` | `tests/test_workflow.py` | Step 1–6 |
| **No External Channels** | 1 combined `message_draft` per customer rebuilt post-allocation | `src/agent/messages.py`, `src/ui/campaigns.py` | `tests/test_guardrails.py` | Step 3 |
| **Dataset Management** | Seeded (`seed=42`) paise DB with `basket_id`, historical outcomes, tags, tiers | `src/db/seed.py`, `src/db/schema.py` | `tests/test_seed.py` | Step 1 |
| **Dynamic Reasoning** | LLM `ParsedInstruction` + signals + low-temp LLM JSON + atomic DB updates | `src/agent/parser.py`, `src/agent/signals.py`, `src/llm/client.py`, `src/agent/lifecycle.py` | `tests/test_parser.py`, `tests/test_signals.py`, `tests/test_llm.py`, `tests/test_lifecycle.py` | Step 2–5 |
| **LLM Choice** | `.env` OpenAI-compatible client (`temperature=0.1`) | `src/config.py`, `src/llm/client.py` | `tests/test_llm.py` + `@pytest.mark.real_llm` | Step 2 |
| **Problem Statement** | FEFO at-risk urgency, eligibility vs relevance, guardrails, allocator, cost avoided | `src/agent/filters.py`, `src/agent/guardrails.py`, `src/agent/allocator.py` | `tests/test_filters.py`, `tests/test_guardrails.py`, `tests/test_allocator.py` | Step 2–6 |

---

## 3. Assumptions & Core Constants

1. **Integer Paise**: `₹1.00 = 100 paise`. Quantity is included in every price-floor, discount, and margin formula.
2. **Core Strategies**: `NO_ACTION`, `NOTIFY`, `DISCOUNT` (same-day validity: `valid_until = today`). `is_today_slow_weekday` and `usual_shopping_day` are still passed as LLM signals.
3. **Discount Cap**: `MAX_DISCOUNT_PCT = 50` (`prefer_low_discount` tightens cap to `15%`).
4. **Configurable Last-Day Price Floor (Always Enforced)**:
   - Standard (`days_left > 0`, or `allow_last_day_floor_exception = False`): `unit_floor_paise = (cost_paise * 105) // 100`.
   - Last-day exception (`days_left == 0` and `allow_last_day_floor_exception = True`): `unit_floor_paise = (cost_paise * 80) // 100`.
   - Selected floor is **always enforced** (never bypassed).
5. **Forward-Only Simulation Dates**: `today >= last_run_date` unless **Reset Demo Data** is clicked. All historical queries filter `date <= today`.

---

## 4. Architecture & Decision Flow

```mermaid
flowchart TD
    A["Manager Input: Date (>= last_run_date), Budget (paise), Instruction"] --> B["0. Expire Stale Reservations & Replace Old Proposed Runs for Today"]
    B --> C["1. LLM Parses Instruction -> ParsedInstruction (if invalid, mark not applied)"]
    C --> D["2. Scan Active Batches Nearing Expiry (Exclude Expired)"]
    D --> E["3. Separate Eligibility (Opt-in, Cooldown, Dedup) & Product Relevance (Safety, History, Prefs)"]
    E --> F["4. FEFO Demand Allocation Across Batches + Signals (Weekday-Adjusted, Heuristic Labels)"]
    F --> G["5. Batch (Customer IDs only, no PII, temp=0.1) -> LLM Per-Product Decisions"]
    G --> H{"6. Guardrails & ID/Batch/Qty Check Pass?"}
    H -- "No (reconsidered == False)" --> I["Ask LLM Once to Reconsider with Remaining Budget & Stock"]
    I --> H2{"Reconsider Pass?"}
    H2 -- "No" --> J["Labelled Fallback: NOTIFY or NO_ACTION only (+ final_decision_note)"]
    H -- "Yes" --> K["7. Allocator (Urgency, At-Risk Cost, Expected Benefit, Offer Cost; no LLM confidence)"]
    H2 -- "Yes" --> K
    J --> K
    K -- "Infeasible & reconsidered == False" --> I
    K -- "Infeasible & reconsidered == True" --> J
    K --> L["8. Rebuild 1 Combined Message per Customer from Validated Offers"]
    L -- "Approve (Atomic Re-check)" --> M["Reserve Stock & Budget (Paid Only); Update last_contacted (Not for NO_ACTION)"]
    M --> N["9. All-or-Nothing Simulate Purchase (Actionable Items) / Ignore / Expire"]
```

---

## 5. Database Schema (SQLite, `PRAGMA foreign_keys = ON`)

1. **`products`**: `id` (PK), `sku` (UNIQUE), `name`, `category`, `price_paise` (INT), `cost_paise` (INT), `allergens` (JSON), `dietary_type`, `tags` (JSON), `is_perishable` (0/1).
2. **`inventory_batches`**: `id` (PK), `product_id` (FK), `batch_code` (UNIQUE), `quantity` (INT), `reserved_quantity` (INT DEFAULT 0), `expiry_date`, `received_date`, `status` (`active` | `depleted` | `expired`). *Invariant*: `0 <= reserved_quantity <= quantity`.
3. **`customers`**: `id` (PK), `name`, `email`, `phone`, `loyalty_tier`, `loyalty_points` (INT), `preferred_categories` (JSON), `preferred_tags` (JSON), `allergies` (JSON), `dietary_preference`, `opt_in` (0/1), `usual_shopping_day` (0..6), `last_contacted_date` (NULL), `created_at`.
4. **`transactions`**: `id` (PK), `basket_id` (TEXT NOT NULL), `customer_id` (FK), `product_id` (FK), `batch_id` (NULL), `quantity` (INT), `unit_price_paise` (INT), `discount_applied_paise` (INT DEFAULT 0), `tx_date`, `weekday` (0..6).
5. **`daily_footfall`**: `date` (PK), `weekday` (0..6), `visitor_count` (INT), `is_slow_day` (0/1).
6. **`daily_budget_ledger`**: `date` (PK), `allocated_budget_paise` (INT), `reserved_budget_paise` (INT DEFAULT 0), `spent_budget_paise` (INT DEFAULT 0). *Invariant*: `reserved_budget_paise + spent_budget_paise <= allocated_budget_paise`. *Budget reduction*: `allocated_budget_paise = max(reserved_budget_paise + spent_budget_paise, budget_input_paise)`.
7. **`campaign_runs`**: `id` (PK), `run_date`, `budget_input_paise` (INT), `manager_instruction`, `parsed_instruction_json` (JSON), `instruction_applied` (0/1), `estimated_cost_avoided_paise` (INT DEFAULT 0), `units_covered` (INT DEFAULT 0), `created_at`.
8. **`campaigns`**: `id` (PK), `run_id` (FK), `customer_id` (FK), `total_offer_cost_paise` (INT), `message_hook`, `message_draft`, `status` (`proposed` | `approved` | `rejected` | `purchased` | `ignored` | `expired`), `created_at`, `decided_at`, `simulated_at`.
9. **`campaign_items`**: `id` (PK), `campaign_id` (FK `ON DELETE CASCADE`), `product_id` (FK), `batch_id` (FK), `quantity` (INT DEFAULT 1), `strategy`, `offer_value` (INT), `offer_cost_paise` (INT), `unit_price_paise` (INT), `unit_cost_paise` (INT), `expiry_date`, `valid_until`, `llm_reason`, `final_decision_note`, `guardrail_status` (`passed` | `reconsidered_passed` | `fallback` | `blocked`), `guardrail_notes` (JSON).
10. **`decision_logs`**: `id` (PK), `run_id` (FK `ON DELETE CASCADE`), `campaign_id` (NULL), `stage`, `entity_ref`, `payload_json` (JSON — preserves both `original_llm_proposal` and `final_decision`), `created_at`.

---

## 6. Formulas, Guardrails & Allocation (All Integer Paise)

### A. Eligibility vs. Relevance & Signals (Queries `date <= today` only)
- **Customer Eligibility**: `opt_in == 1`, `days_since_last_contacted >= 3`, no active `approved`/`purchased` campaign today.
- **Product Safety & Relevance**: No allergen conflict, dietary match, and `(category in preferred_categories) OR (tags & preferred_tags) OR (product/category purchased in last 90d)`.
- **Store vs. Product Signals**:
  - Store visits: `store_visits_30d = COUNT(DISTINCT basket_id)`, `store_recency_days`.
  - Product-specific: `product_purchases_30d`, `product_recency_days`, `product_full_price_ratio` (`product_full_price_txs / product_total_txs`, falling back to overall `full_price_ratio` or `None` / `"unknown"` if 0 txs).
  - Product affinity: `min(1.0, 0.5*(product_purchases_30d/3.0) + 0.3*(category_purchases_30d/4.0) + (0.2 if cat in pref else 0) + (0.1 if tags & pref else 0))`.
  - Historical offer redemption: `past_offers_received_30d = purchased + ignored + expired`. If `0`, `offer_redemption_rate = None` (`"unknown"`, never `0.0`).
- **FEFO Demand Allocation & Urgency**:
  - `weekday_factor(d)`: `(avg footfall on weekday d / overall avg footfall)` clamped to `[0.5, 1.5]` **only if `>= 2` historical observations exist for weekday `d`**; else `1.0`.
  - Product daily demand `base_daily_rate = units_sold_14d / 14.0`. Expected product demand over `[today..max_expiry]` is allocated across active batches in **FEFO order** (`batch_expected_sales = min(batch.available_stock, remaining_expected_demand)`) so demand is never double-counted.
  - `selling_days_left = (expiry_date - today).days + 1`.
  - `at_risk_units = max(0, available_stock - batch_expected_sales)`.
  - `urgency_score = min(1.0, 0.6 * (at_risk_units / max(available_stock, 1)) + 0.4 * (1.0 / selling_days_left))` (combines at-risk stock and expiry proximity).

### B. Guardrails, Reconsideration (Max 1) & Allocation
- **Quantity-Aware Discount & Floor**:
  - `total_price_paise = unit_price_paise * quantity`
  - `offer_cost_paise = (total_price_paise * offer_value + 50) // 100`
  - `total_price_paise - offer_cost_paise >= unit_floor_paise * quantity`
- **Allocation Score (Heuristic Weights, No LLM Confidence)**:
  - `expected_promotional_benefit_paise` (heuristic): `(total_price_paise - offer_cost_paise) * redemption_weight` when `at_risk_units > 0` (`0.7` for `DISCOUNT`, `0.5` for `NOTIFY`), else `0`.
  - Normalize `at_risk_cost_paise`, `expected_promotional_benefit_paise`, and `offer_cost_paise` to `[0.0, 1.0]` by dividing by `max(1, pool_max)`.
  - `alloc_score = 0.35*urgency_score + 0.25*norm_at_risk_cost + 0.25*norm_expected_benefit - 0.15*norm_offer_cost + instruction_boost`.
- **Max 1 Reconsideration**: Track `reconsidered: bool` per opportunity. Any guardrail or allocator failure triggers **at most 1** LLM reconsideration with remaining budget & stock; a second failure goes straight to labelled `NOTIFY` or `NO_ACTION` fallback + `final_decision_note`.

### C. Lifecycle & Estimated Promotional Cost Avoided
- **Approval**: Atomically re-checks budget, stock, eligibility, cooldown, and expiry inside `BEGIN IMMEDIATE`. `NO_ACTION` reserves nothing and never updates `last_contacted_date`. `NOTIFY` reserves no stock.
- **All-or-Nothing Purchase Simulation**: For actionable items (`NOTIFY`, `DISCOUNT`; `NO_ACTION` excluded), checks stock (`unreserved >= qty` for `NOTIFY`, `reserved >= qty` for `DISCOUNT`), expiry, and budget for **every** item before updating; if any fails, aborts cleanly. *(Item-level partial redemption noted as future improvement.)*
- **Estimated Promotional Cost Avoided**: Compared against a `25%` flat discount baseline under **identical budget, stock, and customer constraints**; displayed alongside `Units Covered` and `Simulated Purchases`, explicitly labelled as an estimate (never realized profit).

---

## 7. Exact Pydantic Schemas & LLM Validation
- `ParsedInstruction`: `priority_categories`, `priority_tags`, `max_discount_override` (0..50), `prefer_low_discount`, `tone`, `ignored_unsafe_clauses`. If LLM parsing fails validation, `instruction_applied = False` and UI shows it was not applied.
- `LLMItemDecision`: `product_id: int`, `batch_id: int`, `strategy: Literal["NO_ACTION", "NOTIFY", "DISCOUNT"]` (core), `offer_value: int`, `quantity: int`, `valid_until: date`, `reason: str`.
- Validates `customer_id`, `product_id`, `batch_id`, `quantity`, strategy-specific `offer_value`, duplicate decisions, and missing decisions. Preserves `original_llm_proposal` and `final_decision` in `decision_logs`.

---

## 8. Build Steps & Test Plan
- **Steps 1–6 (Core)**: (1) Foundation & Schema -> (2) Seed Generator (with `basket_id` & historical campaign outcomes) -> (3) Thin Core E2E (`NO_ACTION`, `NOTIFY`, `DISCOUNT`) -> (4) Basic Streamlit UI -> (5) Full Guardrails, Max-1 Reconsideration & Allocator -> (6) Full Atomic Lifecycle, All-or-Nothing Simulation, Forward-Only Date & Cost Avoided.
- **Step 7 (UI Polish & Optional Extended)**: Dashboard + History tabs; optional extended strategies (`LOYALTY_POINTS`, `BUNDLE`, `WEEKDAY_OFFER`) **only after core passes all tests**.
- **Step 8 (Verification & Docs)**: Fresh-setup test, `@pytest.mark.real_llm` contextual appropriateness test, `README.md`, 20 interview Q&As.
