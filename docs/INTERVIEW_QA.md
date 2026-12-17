# 20 Project-Specific Interview Questions & Answers

1. **Why did you separate customer eligibility from product relevance in `src/agent/filters.py`?**
   Customer eligibility (`opt_in`, 3-day `last_contacted_date` cooldown, no active campaign today) depends only on the customer, whereas safety/relevance (allergens, `dietary_preference`, preferred categories/tags, 90-day history) depends on the `(customer, product)` pair. Keeping them separate avoids redundant DB queries and makes audit logs clearer.

2. **How do you prevent double-counting demand across multiple batches of the same product?**
   `allocate_fefo_demand_by_day` in `src/agent/signals.py` walks day-by-day from `today` to `max_expiry`, allocating each day's `weekday_factor`-adjusted demand across active batches with `expiry_date >= d` in FEFO order. Demand after a batch expires is never allocated to it.

3. **How is `weekday_factor` safeguarded when historical footfall data is sparse?**
   `compute_weekday_factors` only computes `(weekday_avg / overall_avg)` when `>= 2` historical observations (`date <= today`) exist for that weekday, clamping to `[0.5, 1.5]` and defaulting to `1.0` otherwise.

4. **Why does `transactions` include `basket_id`?**
   Without `basket_id`, buying 3 items in one trip looks like 3 store visits. `COUNT(DISTINCT basket_id)` measures true store visits (`store_visits_30d`), separate from product-specific purchase counts (`product_purchases_30d`).

5. **How do you handle missing historical discount redemption data?**
   `discount_redemption_rate` in `src/agent/signals.py` only counts completed `DISCOUNT` campaign items (`status in ('purchased', 'ignored', 'expired')`). When count is `0`, it returns `None` (`null` / unknown in the prompt) rather than `0.0`, so the LLM does not mistake a new/untargeted customer for a non-responder.

6. **How does the LLM decide between `NOTIFY` and `DISCOUNT`?**
   `DECISION_SYSTEM_PROMPT` instructs the LLM to weigh `heuristic_full_price_likelihood`, `product_affinity_score`, `discount_redemption_rate`, `at_risk_units`, `urgency_score`, `is_today_slow_weekday`, and `matches_usual_day` to judge whether a discount will create an **extra purchase** rather than subsidize one that would happen anyway.

7. **Why did you remove LLM confidence from the budget allocator?**
   LLM confidence scores are uncalibrated self-reports. Instead, `score_and_allocate` in `src/agent/allocator.py` uses a deterministic heuristic over normalized `urgency_score`, `at_risk_cost_paise`, `gross_margin_at_risk_paise`, `offer_cost_paise`, and `ParsedInstruction` priority boost.

8. **Why store money in integer paise instead of floats?**
   Floating-point arithmetic introduces rounding drift (e.g. `0.1 + 0.2 != 0.3`). Integer paise (`100 paise = ₹1.00`) with ceiling floor rounding `(cost_paise * floor_pct + 99) // 100` and half-up discount rounding `(total_price_paise * pct + 50) // 100` guarantees exact ledger invariants.

9. **How is the last-day price-floor exception controlled?**
   `allow_last_day_floor_exception` in `src/config.py` defaults to `False` (`105%` of cost). When explicitly enabled for `days_left == 0`, the floor shifts to `80%` of cost, and `validate_item_decision` always enforces the selected floor.

10. **How do you guarantee termination when offers fail guardrails or budget checks?**
    Each `(customer_id, product_id, batch_id)` opportunity tracks `reconsidered: bool`. Across both guardrails (`orchestrator.py`) and allocation (`allocator.py`), the LLM can be asked to reconsider **at most once** with remaining budget/stock. Any second failure goes straight to `build_safe_fallback_item` (`NOTIFY` or `NO_ACTION`).

11. **Why are `message_draft`s built in Python after allocation instead of trusting LLM text?**
    LLMs can hallucinate prices or keep stale discount percentages after guardrails/allocation modify an offer. `render_customer_message` in `src/agent/messages.py` generates all prices, discounts, and validity dates deterministically from the final validated `campaign_items` rows.

12. **How do you protect customer PII in LLM calls?**
    `CustomerSignalContext` and `build_decision_user_prompt` send `customer_id` and behavioural signals only—never `name`, `email`, or `phone`. The customer's first name is merged locally in `messages.py` after the LLM responds.

13. **How do you defend against prompt injection in the manager's instruction?**
    `parse_manager_instruction` uses a strict `ParsedInstruction` Pydantic schema that can only set priority categories/tags, tone, or *tighten* `max_discount_override` (`<= 50%`). All safety, opt-in, allergen, floor, and budget rules live in deterministic Python (`filters.py`, `guardrails.py`) outside the LLM. If parsing fails, `instruction_applied = False` is shown in the UI.

14. **What happens if the LLM returns invented, duplicate, or missing IDs?**
    `orchestrator.py` checks `expected_cids`, rejects invented/duplicate `customer_id`s and `product_id`s, verifies `batch_id` matches the customer's FEFO batch, and routes invalid/missing items to safe fallback while logging `decision_source = "fallback"`.

15. **How do you prevent race conditions or double approvals/purchases?**
    `approve_campaign` and `simulate_purchase` in `src/agent/lifecycle.py` execute inside `BEGIN IMMEDIATE` SQLite transactions, re-verifying `status == 'proposed'` (or `'approved'`), eligibility, expiry, aggregate stock, and remaining budget before mutating any row.

16. **Why does `NOTIFY` not reserve stock, and what happens during `simulate_purchase`?**
    `NOTIFY` is a `₹0` freshness alert, not a held promotion, so it does not lock inventory from other shoppers. Consequently, `simulate_purchase` checks `unreserved_stock >= quantity` for `NOTIFY` items before executing.

17. **What does "all-or-nothing purchase simulation" mean in `simulate_purchase`?**
    For a multi-product campaign, `simulate_purchase` aggregates required reserved and unreserved stock per `batch_id` and total budget across all actionable items (`NO_ACTION` excluded). If any item fails stock, expiry, or budget validation, the transaction rolls back with zero changes.

18. **Who expires stale reservations and how are double-releases prevented?**
    `expire_stale_reservations(conn, today)` runs inside `BEGIN IMMEDIATE` at the start of every campaign run and Dashboard load, transitioning `approved` campaigns with `valid_until < today` or `expiry_date < today` to `status = 'expired'`. Because status changes to `'expired'`, repeated runs never re-process them.

19. **How is "Estimated Promotional Cost Avoided" calculated and what are its limits?**
    `orchestrator.py` simulates a flat `25%` discount baseline in priority order under the **same** budget, stock, and customer constraints, and computes `baseline_cost_paise - actual_cost_paise`. It is explicitly labelled as an estimate (not realized profit) because it assumes `NOTIFY` recipients buy without a discount.

20. **How do you test the system without burning API credits while still verifying live LLM behaviour?**
    The main `pytest` suite runs offline using `MockCoreLLMClient` and `ReconsiderMockLLM` (plus `AppTest` for Streamlit), while `tests/test_real_llm.py` provides an opt-in `@pytest.mark.real_llm` test gated by `RUN_REAL_LLM=1` and a valid `LLM_API_KEY`.
