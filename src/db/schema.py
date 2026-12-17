"""SQLite DDL for all 10 tables in the Retail Expiry Campaigner database."""

from __future__ import annotations

import sqlite3

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    price_paise INTEGER NOT NULL CHECK (price_paise > 0),
    cost_paise INTEGER NOT NULL CHECK (cost_paise >= 0),
    allergens TEXT NOT NULL DEFAULT '[]',
    dietary_type TEXT NOT NULL CHECK (dietary_type IN ('veg', 'non_veg', 'vegan')),
    tags TEXT NOT NULL DEFAULT '[]',
    is_perishable INTEGER NOT NULL DEFAULT 1 CHECK (is_perishable IN (0, 1))
);

CREATE TABLE IF NOT EXISTS inventory_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    batch_code TEXT NOT NULL UNIQUE,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    reserved_quantity INTEGER NOT NULL DEFAULT 0 CHECK (reserved_quantity >= 0),
    expiry_date TEXT NOT NULL,
    received_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'depleted', 'expired')),
    CHECK (reserved_quantity <= quantity)
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT NOT NULL,
    loyalty_tier TEXT NOT NULL CHECK (loyalty_tier IN ('bronze', 'silver', 'gold', 'platinum')),
    loyalty_points INTEGER NOT NULL DEFAULT 0 CHECK (loyalty_points >= 0),
    preferred_categories TEXT NOT NULL DEFAULT '[]',
    preferred_tags TEXT NOT NULL DEFAULT '[]',
    allergies TEXT NOT NULL DEFAULT '[]',
    dietary_preference TEXT NOT NULL DEFAULT 'any' CHECK (dietary_preference IN ('any', 'veg', 'vegan')),
    opt_in INTEGER NOT NULL DEFAULT 1 CHECK (opt_in IN (0, 1)),
    usual_shopping_day INTEGER NOT NULL CHECK (usual_shopping_day BETWEEN 0 AND 6),
    last_contacted_date TEXT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    basket_id TEXT NOT NULL,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    batch_id INTEGER NULL REFERENCES inventory_batches(id) ON DELETE SET NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise >= 0),
    discount_applied_paise INTEGER NOT NULL DEFAULT 0 CHECK (discount_applied_paise >= 0),
    tx_date TEXT NOT NULL,
    weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6)
);

CREATE TABLE IF NOT EXISTS daily_footfall (
    date TEXT PRIMARY KEY,
    weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    visitor_count INTEGER NOT NULL CHECK (visitor_count >= 0),
    is_slow_day INTEGER NOT NULL CHECK (is_slow_day IN (0, 1))
);

CREATE TABLE IF NOT EXISTS daily_budget_ledger (
    date TEXT PRIMARY KEY,
    allocated_budget_paise INTEGER NOT NULL CHECK (allocated_budget_paise >= 0),
    reserved_budget_paise INTEGER NOT NULL DEFAULT 0 CHECK (reserved_budget_paise >= 0),
    spent_budget_paise INTEGER NOT NULL DEFAULT 0 CHECK (spent_budget_paise >= 0),
    CHECK (reserved_budget_paise + spent_budget_paise <= allocated_budget_paise)
);

CREATE TABLE IF NOT EXISTS campaign_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    budget_input_paise INTEGER NOT NULL CHECK (budget_input_paise >= 0),
    manager_instruction TEXT NOT NULL DEFAULT '',
    parsed_instruction_json TEXT NOT NULL DEFAULT '{}',
    instruction_applied INTEGER NOT NULL DEFAULT 1 CHECK (instruction_applied IN (0, 1)),
    estimated_cost_avoided_paise INTEGER NOT NULL DEFAULT 0,
    units_covered INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES campaign_runs(id) ON DELETE CASCADE,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    total_offer_cost_paise INTEGER NOT NULL DEFAULT 0 CHECK (total_offer_cost_paise >= 0),
    message_hook TEXT NOT NULL DEFAULT '',
    message_draft TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed'
        CHECK (status IN ('proposed', 'approved', 'rejected', 'purchased', 'ignored', 'expired')),
    created_at TEXT NOT NULL,
    decided_at TEXT NULL,
    simulated_at TEXT NULL
);

CREATE TABLE IF NOT EXISTS campaign_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    batch_id INTEGER NOT NULL REFERENCES inventory_batches(id) ON DELETE CASCADE,
    quantity INTEGER NOT NULL DEFAULT 1 CHECK (quantity > 0),
    strategy TEXT NOT NULL CHECK (strategy IN ('NO_ACTION', 'NOTIFY', 'DISCOUNT', 'LOYALTY_POINTS', 'BUNDLE', 'WEEKDAY_OFFER')),
    offer_value INTEGER NOT NULL DEFAULT 0 CHECK (offer_value >= 0),
    offer_cost_paise INTEGER NOT NULL DEFAULT 0 CHECK (offer_cost_paise >= 0),
    unit_price_paise INTEGER NOT NULL CHECK (unit_price_paise >= 0),
    unit_cost_paise INTEGER NOT NULL CHECK (unit_cost_paise >= 0),
    expiry_date TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    llm_reason TEXT NOT NULL DEFAULT '',
    final_decision_note TEXT NOT NULL DEFAULT '',
    guardrail_status TEXT NOT NULL DEFAULT 'passed'
        CHECK (guardrail_status IN ('passed', 'reconsidered_passed', 'fallback', 'blocked')),
    guardrail_notes TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS decision_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES campaign_runs(id) ON DELETE CASCADE,
    campaign_id INTEGER NULL REFERENCES campaigns(id) ON DELETE SET NULL,
    stage TEXT NOT NULL,
    entity_ref TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_batches_expiry ON inventory_batches(expiry_date, status);
CREATE INDEX IF NOT EXISTS idx_tx_customer_date ON transactions(customer_id, tx_date);
CREATE INDEX IF NOT EXISTS idx_tx_basket ON transactions(basket_id);
CREATE INDEX IF NOT EXISTS idx_campaigns_run_status ON campaigns(run_id, status);
"""


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes if they do not exist."""
    conn.executescript(SCHEMA_SQL)
