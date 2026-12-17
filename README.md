# Retail Expiry Campaigner

An agentic retail margin-protection and perishable-expiry campaign system built for the **Cymonic Agentic Workforce Hackathon**.

---

## 1. Business Problem & Solution
Local retail stores lose margin in two ways:
1. **Perishable Spoilage**: Dairy, bakery, produce, and deli items expire unsold—especially on slow weekdays.
2. **Blanket Discounting**: Giving every customer the same flat discount erodes margin on loyal full-price buyers who would have purchased anyway, and quickly exhausts the store's daily promotional budget.

**Solution**: An agentic workflow that scans expiring inventory (FEFO), separates customer eligibility from product relevance, computes store-visit and product-specific behavioural signals, uses an LLM (`temperature=0.1`, zero PII) to decide per-product strategies (`NO_ACTION`, `NOTIFY`, `DISCOUNT`), enforces deterministic integer-paise guardrails and a simple heuristic budget allocator (with max-1 LLM reconsideration), and manages atomic approval and purchase/ignore simulation in SQLite.

---

## 2. Architecture & Technology Stack
- **Language & UI**: Python 3.11+, Streamlit (3 clean tabs: Dashboard, Campaign Generator, History & Audit)
- **Database**: SQLite (`PRAGMA foreign_keys = ON`, `BEGIN IMMEDIATE` atomic transactions, 10 normalized tables)
- **Validation & LLM**: Pydantic v2, `openai` SDK (OpenAI-compatible endpoint via `.env`), `python-dotenv`
- **Testing**: `pytest` + Streamlit `AppTest`

---

## 3. Installation & Configuration
```bash
python -m venv .venv
.venv\Scripts\activate      # Windows
pip install -r requirements.txt
copy .env.example .env      # Add your LLM_API_KEY, LLM_BASE_URL, LLM_MODEL
streamlit run app.py
```
- `.env` is gitignored; `.env.example` contains placeholders only.
- If `LLM_API_KEY` is omitted, the app runs safely in clearly labelled `fallback` mode (`NOTIFY` / `NO_ACTION` only).

---

## 4. Database & Dataset Overview
Seeded deterministically (`seed=42`, anchor date `2026-12-16` Wednesday slow day) in **integer paise** (`100 paise = ₹1.00`):
- `products` (10 items across Dairy, Bakery, Produce, Meat & Deli, Beverages, Snacks)
- `inventory_batches` (9 batches: expired, last-day, multi-batch FEFO, limited 2-unit stock, far-future)
- `customers` (14 personas: loyal full-price, price-sensitive, multi-product, new customer, opted-out, dairy-allergic, vegan, cooldown)
- `transactions` (with `basket_id` separating store visits from item purchases)
- `daily_footfall`, `daily_budget_ledger`, `campaign_runs`, `campaigns`, `campaign_items`, `decision_logs`

---

## 5. Agent Decision-Making Workflow
1. **Expire & Replace**: `expire_stale_reservations` releases past-due approved reservations; unapproved `proposed` campaigns for `today` are replaced.
2. **Parse Instruction**: LLM parses optional manager guidance into `ParsedInstruction` (if invalid, `instruction_applied = False`).
3. **Scan & Filter**: FEFO expiry scan (`0..5` days), customer eligibility (opt-in, 3-day cooldown, dedup), and product safety/relevance (allergens, diet, preferences/90d history).
4. **Signals & Day-by-Day FEFO Demand**: Allocates weekday-adjusted demand day-by-day across batches (`expiry_date >= d`) without double counting; computes `at_risk_units`, `urgency_score`, store visits, product affinity, and `discount_redemption_rate` (`None` when unknown).
5. **LLM Reasoning**: Batches (`<= 10` customers, IDs only, no PII) return `NO_ACTION`, `NOTIFY`, or `DISCOUNT` per product plus 1 combined `message_hook`.
6. **Guardrails & Heuristic Allocator**: Enforces quantity-aware integer-paise price floors (ceiling-rounded; last-day `80%` exception disabled by default) and budget. Infeasible items get **at most 1** LLM reconsideration with remaining budget/stock, then fall back to labelled `NOTIFY`/`NO_ACTION`.
7. **Message Rebuild**: `messages.py` generates 1 combined on-screen message per customer from validated values.

---

## 6. Guardrails & Budget Allocation
- **Price Floor**: `unit_floor_paise = (cost_paise * floor_pct + 99) // 100` (`105%` standard; `80%` last-day only when enabled).
- **Discount Rounding**: `offer_cost_paise = (unit_price_paise * quantity * pct + 50) // 100`.
- **Heuristic Allocator**: Ranks by `0.40*urgency + 0.30*norm_at_risk_cost + 0.25*norm_margin_at_risk - 0.15*norm_offer_cost + instruction_boost` (no LLM confidence).

---

## 7. Campaign Lifecycle
- **Approve**: Atomically re-checks eligibility, stock, expiry, and budget (`BEGIN IMMEDIATE`). `DISCOUNT` reserves stock and budget; `NOTIFY` checks unreserved stock without reserving; `NO_ACTION` reserves nothing and never updates `last_contacted_date`.
- **Simulate Purchase**: All-or-nothing validation across all actionable items (`NOTIFY` checks unreserved stock; `DISCOUNT` checks reserved stock). Inserts `transactions` with `basket_id`, awards loyalty points, decrements stock, and moves reserved budget to spent budget.
- **Simulate Ignore / Expire**: Releases reserved stock and reserved budget.

---

## 8. 5-Minute Demo Sequence
1. **Dashboard**: Show slow weekday (`2026-12-16`), `₹500.00` budget, expiring batches, and at-risk units.
2. **Run with Instruction**: Enter `"Clear dairy first, keep discounts low"` -> show `ParsedInstruction`, `NOTIFY` vs `DISCOUNT` vs `NO_ACTION`, combined message draft, and **Estimated Promotional Cost Avoided** (`₹`).
3. **Approve & Simulate**: Approve -> verify **Reserved Budget** increases -> **Simulate Purchase** (inserts transaction, updates points/stock/spend) -> **Simulate Ignore** (releases stock/budget).
4. **Reset & Zero Budget**: Click **Reset Demo Data**, set Daily Budget to `₹0.00`, run -> confirm `₹0.00` spend and only `NOTIFY`/`NO_ACTION`.
5. **History & Audit**: Show `campaign_runs`, `transactions`, and `decision_logs`.

---

## 9. Testing Instructions
```bash
# Offline deterministic suite (no API key needed)
pytest -v

# Optional live LLM contextual check (requires valid LLM_API_KEY in .env)
RUN_REAL_LLM=1 pytest -m real_llm -v
```

---

## 10. Assumptions & Limitations
- Single-store local SQLite deployment; simulated customer responses are manual UI actions rather than live POS webhooks.
- **Estimated Promotional Cost Avoided** compares against a flat `25%` discount baseline under identical constraints; it assumes `NOTIFY` recipients convert without a discount and is an estimate, not realized profit.
- Forward-only simulation dates are enforced unless **Reset Demo Data** is clicked.

---

## 11. Future Improvements
- Item-level partial redemption within a multi-product campaign.
- Optional extended strategies (`LOYALTY_POINTS`, `BUNDLE`, `WEEKDAY_OFFER`) layered onto the validated core.
- Live POS / loyalty-app webhook integration.
