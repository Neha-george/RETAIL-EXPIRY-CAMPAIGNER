# Retail Expiry Campaigner — Architecture & Implementation Plan

> **Source of Truth**: The Official Cymonic Problem Statement (`Retail Expiry Campaigner`).
> **Currency & Rounding**: All monetary values use **integer paise** (`100 paise = ₹1.00`). Minimum price floors round **upwards** (`(cost_paise * floor_pct + 99) // 100`). Discount amounts use half-up integer rounding (`(total_price_paise * pct + 50) // 100`).
> **Core Scope First**: Prioritizes `NO_ACTION`, `NOTIFY`, and `DISCOUNT` with same-day validity (`valid_until = today`). Extended strategies (`LOYALTY_POINTS`, `BUNDLE`, `WEEKDAY_OFFER`) are optional and deferred until the complete core workflow passes all tests.

---

## 1. Problem, Users & Success Measures

Local retail stores lose margin to perishable spoilage (especially on slow weekdays) and blanket discounts that subsidize full-price buyers while exhausting limited daily promotional budgets.

- **Success Measures**:
  - Dynamic LLM reasoning over labeled signals & heuristic estimates (judging whether an incentive creates an **extra purchase**, never hardcoded `if/else` strategy selection).
  - Quantity-aware integer-paise math, day-by-day FEFO demand allocation, atomic DB invariants, and full audit logs.
  - Deterministic offline `pytest` suite + opt-in live LLM contextual appropriateness test (`@pytest.mark.real_llm`).

---

## 2. Traceability Table (Official Statement -> Feature -> File -> Test -> Demo)

| Official Statement Requirement | Implemented Feature | Target File(s) | Test Coverage | Demo Step |
| :--- | :--- | :--- | :--- | :--- |
| **UI**: Clean, functional Streamlit | 3-tab Streamlit app (Dashboard, Campaign Generator, History) | `app.py`, `src/ui/*.py` | `tests/test_workflow.py` | Step 1–6 |
| **No External Channels** | 1 combined `message_draft` per customer rebuilt post-allocation | `src/agent/messages.py`, `src/ui/campaigns.py` | `tests/test_guardrails.py` | Step 3 |
| **Dataset Management** | Seeded (`seed=42`) paise DB with `basket_id`, historical discount outcomes, tags, tiers | `src/db/seed.py`, `src/db/schema.py` | `tests/test_seed.py` | Step 1 |
| **Dynamic Reasoning** | LLM `ParsedInstruction` + signals + low-temp LLM JSON + atomic DB updates | `src/agent/parser.py`, `src/agent/signals.py`, `src/llm/client.py`, `src/agent/lifecycle.py` | `tests/test_parser.py`, `tests/test_signals.py`, `tests/test_llm.py`, `tests/test_lifecycle.py` | Step 2–5 |
| **LLM Choice** | `.env` OpenAI-compatible client (`temperature=0.1`) | `src/config.py`, `src/llm/client.py` | `tests/test_llm.py` + `@pytest.mark.real_llm` | Step 2 |
| **Problem Statement** | Day-by-day FEFO urgency, eligibility vs relevance, guardrails, allocator, cost avoided | `src/agent/filters.py`, `src/agent/guardrails.py`, `src/agent/allocator.py` | `tests/test_filters.py`, `tests/test_guardrails.py`, `tests/test_allocator.py` | Step 2–6 |

---

## 3. Core Constants & Rules

1. **Integer Paise**: `₹1.00 = 100 paise`. Quantity is included in every price-floor, discount, and margin formula.
2. **Core Strategies**: `NO_ACTION`, `NOTIFY`, `DISCOUNT` (same-day validity: `valid_until = today`). `is_today_slow_weekday` and `usual_shopping_day` are passed as LLM signals.
3. **Discount Cap**: `MAX_DISCOUNT_PCT = 50` (`prefer_low_discount` tightens cap to `15%`).
4. **Configurable Last-Day Price Floor (Disabled by Default, Always Enforced)**:
   - `allow_last_day_floor_exception: bool = False` (default `False`).
   - Standard (`days_left > 0` or exception disabled): `unit_floor_paise = (cost_paise * 105 + 99) // 100` (ceiling).
   - Last-day exception (`days_left == 0` and `allow_last_day_floor_exception = True`): `unit_floor_paise = (cost_paise * 80 + 99) // 100` (ceiling).
   - The selected floor is **always enforced** (never bypassed).
5. **Forward-Only Simulation Dates**: `today >= last_run_date` unless **Reset Demo Data** is clicked. All historical queries filter `date <= today`.

---

## 4. Architecture & Decision Flow

```mermaid
flowchart TD
    A["Manager Input: Date (>= last_run_date), Budget (paise), Instruction"] --> B["0. Expire Stale Reservations & Replace Old Proposed Runs for Today"]
    B --> C["1. LLM Parses Instruction -> ParsedInstruction (if invalid, mark not applied)"]
    C --> D["2. Scan Active Batches Nearing Expiry (Exclude Expired)"]
    D --> E["3. Separate Eligibility (Opt-in, Cooldown, Dedup) & Product Relevance (Safety, History, Prefs)"]
    E --> F["4. Day-by-Day FEFO Demand Allocation + Signals (Weekday-Adjusted, Heuristic Labels)"]
    F --> G["5. Batch (Customer IDs only, no PII, temp=0.1) -> LLM Per-Product Decisions"]
    G --> H{"6. Guardrails & ID/Batch/Qty Check Pass?"}
    H -- "No & reconsidered == False" --> I["Ask LLM Once to Reconsider with Remaining Budget & Stock (reconsidered = True)"]
    I --> H2{"Reconsider Pass?"}
    H2 -- "No" --> J["Labelled Fallback: NOTIFY or NO_ACTION only (+ final_decision_note)"]
    H -- "Yes" --> K["7. Heuristic Allocator (Urgency, At-Risk Cost, Offer Cost; no LLM confidence)"]
    H2 -- "Yes" --> K
    J --> K
    K -- "Infeasible & reconsidered == False" --> I
    K -- "Infeasible & reconsidered == True" --> J
    K --> L["8. Rebuild 1 Combined Message per Customer from Validated Offers"]
    L -- "Approve (Atomic Re-check)" --> M["Reserve Stock & Budget (Paid Only); Update last_contacted (Not for NO_ACTION)"]
    M --> N["9. Atomic All-or-Nothing Purchase Simulation (Actionable Items) / Ignore / Expire"]
```

---

## 5. Database Schema (10 Tables, `PRAGMA foreign_keys = ON`)

1. **`products`**: `id` (PK), `sku` (UNIQUE), `name`, `category`, `price_paise` (INT), `cost_paise` (INT), `allergens` (JSON), `dietary_type`, `tags` (JSON), `is_perishable` (0/1).
2. **`inventory_batches`**: `id` (PK), `product_id` (FK), `batch_code` (UNIQUE), `quantity` (INT), `reserved_quantity` (INT DEFAULT 0), `expiry_date`, `received_date`, `status` (`active` | `depleted` | `expired`). *Invariant*: `0 <= reserved_quantity <= quantity`.
3. **`customers`**: `id` (PK), `name`, `email`, `phone`, `loyalty_tier`, `loyalty_points` (INT), `preferred_categories` (JSON), `preferred_tags` (JSON), `allergies` (JSON), `dietary_preference`, `opt_in` (0/1), `usual_shopping_day` (0..6), `last_contacted_date` (NULL), `created_at`.
4. **`transactions`**: `id` (PK), `basket_id` (TEXT NOT NULL), `customer_id` (FK), `product_id` (FK), `batch_id` (NULL), `quantity` (INT), `unit_price_paise` (INT), `discount_applied_paise` (INT DEFAULT 0), `tx_date`, `weekday` (0..6).
5. **`daily_footfall`**: `date` (PK), `weekday` (0..6), `visitor_count` (INT), `is_slow_day` (0/1).
6. **`daily_budget_ledger`**: `date` (PK), `allocated_budget_paise` (INT), `reserved_budget_paise` (INT DEFAULT 0), `spent_budget_paise` (INT DEFAULT 0). *Invariant*: `reserved_budget_paise + spent_budget_paise <= allocated_budget_paise`. *Budget reduction*: `allocated_budget_paise = max(reserved_budget_paise + spent_budget_paise, budget_input_paise)`.
7. **`campaign_runs`**: `id` (PK), `run_date`, `budget_input_paise` (INT), `manager_instruction`, `parsed_instruction_json` (JSON), `instruction_applied` (0/1), `estimated_cost_avoided_paise` (INT DEFAULT 0), `units_covered` (INT DEFAULT 0), `created_at`.
8. **`campaigns`**: `id` (PK), `run_id` (FK), `customer_id` (FK), `total_offer_cost_paise` (INT), `message_hook`, `message_draft`, `status` (`proposed` | `approved` | `rejected` | `purchased` | `ignored` | `expired`), `created_at`, `decided_at`, `simulated_at`.
9. **`campaign_items`**: `id` (PK), `campaign_id` (FK `ON DELETE CASCADE`), `product_id` (FK), `batch_id` (FK), `quantity` (INT DEFAULT 1), `strategy`, `offer_value` (INT), `offer_cost_paise` (INT), `unit_price_paise` (INT), `unit_cost_paise` (INT), `expiry_date`, `valid_until`, `llm_reason`, `final_decision_note`, `guardrail_status` (`passed` | `reconsidered_passed` | `fallback` | `blocked`), `guardrail_notes` (JSON).
10. **`decision_logs`**: `id` (PK), `run_id` (FK `ON DELETE CASCADE`), `campaign_id` (NULL), `stage`, `entity_ref`, `payload_json` (JSON preserving `original_llm_proposal` and `final_decision`), `created_at`.

---

## 6. Formulas, Guardrails, Allocation & Lifecycle

### A. Eligibility vs. Relevance & Signals (Historical Queries `date <= today`)
- **Customer Eligibility**: `opt_in == 1`, `days_since_last_contacted >= 3`, no active `approved`/`purchased` campaign today.
- **Product Safety & Relevance**: No allergen conflict, dietary match, and `(category in preferred_categories) OR (tags & preferred_tags) OR (product/category purchased in last 90d)`.
- **Store vs. Product Signals**:
  - Store visits: `store_visits_30d = COUNT(DISTINCT basket_id)`, `store_recency_days`.
  - Product-specific: `product_purchases_30d`, `product_recency_days`, `product_full_price_ratio` (`product_full_price_txs / product_total_txs` if `> 0`, else overall `full_price_ratio`, else `None`).
  - Product affinity: `min(1.0, 0.5*(product_purchases_30d/3.0) + 0.3*(category_purchases_30d/4.0) + (0.2 if cat in pref else 0) + (0.1 if tags & pref else 0))`.
  - Historical discount redemption rate: Computed from completed, previously activated `DISCOUNT` items (`status in ('purchased', 'ignored', 'expired')`) as `purchased / total`. If `total == 0`, remains `None` (`"unknown"`, never `0.0`).
- **Day-by-Day FEFO Demand Allocation & Urgency**:
  - `weekday_factor(d)`: `(avg footfall on weekday d / overall avg footfall)` clamped to `[0.5, 1.5]` **only if `>= 2` historical observations exist for weekday `d`**; else `1.0`.
  - For each day `d` in `[today .. max_batch_expiry]`, `daily_demand(d) = (units_sold_14d / 14.0) * weekday_factor(d.weekday())`. Allocate `daily_demand(d)` across active batches **with `expiry_date >= d`** in FEFO order so demand after a batch's expiry is never allocated to that batch.
  - `selling_days_left = (expiry_date - today).days + 1`.
  - `at_risk_units = max(0, available_stock - round(allocated_expected_sales))`.
  - `urgency_score = min(1.0, 0.6 * (at_risk_units / max(available_stock, 1)) + 0.4 * (1.0 / selling_days_left))`.

### B. Guardrails, Max-1 Reconsideration & Simple Allocation Heuristic
- **Quantity-Aware Discount & Ceiling Price Floor**:
  - `total_price_paise = unit_price_paise * quantity`
  - `offer_cost_paise = (total_price_paise * offer_value + 50) // 100`
  - `total_price_paise - offer_cost_paise >= unit_floor_paise * quantity`
- **Simple Allocation Heuristic (No LLM Confidence)**:
  - `at_risk_cost_paise = at_risk_units * unit_cost_paise`
  - `gross_margin_at_risk_paise = at_risk_units * max(0, unit_price_paise - unit_cost_paise)`
  - Normalize `at_risk_cost_paise`, `gross_margin_at_risk_paise`, and `offer_cost_paise` to `[0.0, 1.0]` by dividing by `max(1, pool_max)`.
  - `alloc_score = 0.40 * urgency_score + 0.30 * norm_at_risk_cost + 0.25 * norm_margin_at_risk - 0.15 * norm_offer_cost + instruction_boost` (`+0.15` if matching `ParsedInstruction` priority).
- **Guaranteed Termination (Max 1 Reconsideration)**: Track `reconsidered: bool` per opportunity. Any guardrail or allocator failure triggers **at most 1** LLM reconsideration with remaining budget & stock; a second failure goes directly to validated `NOTIFY` or `NO_ACTION` fallback + `final_decision_note`.

### C. Lifecycle & Promotional Cost Avoided
- **Approval**: Atomically re-checks budget, stock, eligibility, cooldown, and expiry inside `BEGIN IMMEDIATE`. `NO_ACTION` reserves nothing and never updates `last_contacted_date`. `NOTIFY` reserves no stock.
- **Atomic All-or-Nothing Purchase Simulation**: Inside one `BEGIN IMMEDIATE` transaction, exclude `NO_ACTION` items, aggregate required stock per `batch_id` (unreserved for `NOTIFY`, reserved for `DISCOUNT`) and total budget/spend across all actionable items, and validate expiry (`expiry_date >= today`, `valid_until >= today`). If any check fails, roll back everything and report why. *(Item-level redemption noted as future improvement.)*
- **Estimated Promotional Cost Avoided**: `baseline_cost_paise - actual_cost_paise`, where `baseline_cost_paise` applies a flat `25%` discount in priority order under **identical budget, stock, and customer constraints**. Displayed alongside `Units Covered` and `Simulated Purchases`, explicitly labelled as an estimate (never realized profit).

---

## 7. Exact Pydantic Schemas & LLM Validation
- `ParsedInstruction`: `priority_categories`, `priority_tags`, `max_discount_override` (0..50), `prefer_low_discount`, `tone`, `ignored_unsafe_clauses`. Invalid parse -> `instruction_applied = False`.
- `LLMItemDecision`: `product_id: int`, `batch_id: int`, `strategy: Literal["NO_ACTION", "NOTIFY", "DISCOUNT"]`, `offer_value: int`, `quantity: int`, `valid_until: date`, `reason: str`.
- Validates `customer_id`, `product_id`, `batch_id`, `quantity`, strategy-specific `offer_value`, duplicate decisions, and missing decisions. Preserves `original_llm_proposal` and `final_decision` in `decision_logs`.

---

## 8. Build Steps & Test Plan
- **Steps 1–6 (Core)**: (1) Foundation & Schema -> (2) Seed Generator (with `basket_id` & historical `DISCOUNT` outcomes) -> (3) Thin Core E2E (`NO_ACTION`, `NOTIFY`, `DISCOUNT`) -> (4) Basic Streamlit UI -> (5) Full Guardrails, Max-1 Reconsideration & Heuristic Allocator -> (6) Full Atomic Lifecycle, All-or-Nothing Simulation, Forward-Only Date & Cost Avoided.
- **Step 7 (UI Polish & Optional Extended)**: Dashboard + History tabs; optional extended strategies (`LOYALTY_POINTS`, `BUNDLE`, `WEEKDAY_OFFER`) **only after core passes all tests**.
- **Step 8 (Verification & Docs)**: Fresh-setup test, `@pytest.mark.real_llm` contextual appropriateness test, `README.md`, 20 interview Q&As.
- **Required Edge-Case Tests**: No expiring stock/match, new customer, `₹0` budget, more customers than units, multiple FEFO batches, multi-product combined message, repeated runs/double approval, post-expiry redemption, forward-only date, LLM timeout/rate-limit/bad JSON/missing-duplicate-invented IDs, prompt injection, same customer receiving different decisions under changed urgency/demand/budget.
