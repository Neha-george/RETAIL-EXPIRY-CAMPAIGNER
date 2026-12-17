"""Deterministic seeded dataset generator (all money in integer paise)."""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, timedelta

from src.db.connection import transaction
from src.db.schema import init_db

# Wednesday (weekday=2), a slow weekday in our store footfall profile
DEFAULT_SEED_DATE = date(2026, 12, 16)


def reset_database(conn: sqlite3.Connection, base_date: date = DEFAULT_SEED_DATE) -> None:
    """Clear all rows and re-seed deterministically."""
    init_db(conn)
    with transaction(conn, immediate=True):
        for table in (
            "decision_logs",
            "campaign_items",
            "campaigns",
            "campaign_runs",
            "daily_budget_ledger",
            "daily_footfall",
            "transactions",
            "inventory_batches",
            "customers",
            "products",
        ):
            conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
    seed_database(conn, base_date=base_date)


def seed_database(conn: sqlite3.Connection, base_date: date = DEFAULT_SEED_DATE) -> None:
    """Populate the database with reproducible retail data in integer paise."""
    init_db(conn)
    rng = random.Random(42)
    created_ts = f"{base_date.isoformat()}T09:00:00"

    with transaction(conn, immediate=True):
        # 1. Products (prices & costs in paise)
        products = [
            ("SKU-DAI-01", "Greek Yogurt 400g", "Dairy", 18000, 11000, ["dairy"], "veg", ["breakfast", "protein", "fresh"], 1),
            ("SKU-DAI-02", "Fresh Malai Paneer 200g", "Dairy", 14000, 9000, ["dairy"], "veg", ["cooking", "protein", "fresh"], 1),
            ("SKU-DAI-03", "Almond Milk 1L", "Dairy", 22000, 14000, ["nuts"], "vegan", ["breakfast", "plant-based"], 1),
            ("SKU-BAK-01", "Artisan Sourdough Loaf", "Bakery", 15000, 9000, ["gluten"], "vegan", ["breakfast", "artisan"], 1),
            ("SKU-BAK-02", "Butter Croissant 2-Pack", "Bakery", 16000, 9500, ["dairy", "gluten"], "veg", ["breakfast", "snack"], 1),
            ("SKU-PRO-01", "Organic Strawberries 250g", "Produce", 20000, 12000, [], "vegan", ["fruit", "organic", "fresh"], 1),
            ("SKU-PRO-02", "Baby Spinach Pack", "Produce", 8000, 4500, [], "vegan", ["organic", "salad", "fresh"], 1),
            ("SKU-DEL-01", "Herb Chicken Salad Bowl", "Meat & Deli", 25000, 15000, [], "non_veg", ["lunch", "protein", "fresh"], 1),
            ("SKU-BEV-01", "Cold-Pressed Orange Juice", "Beverages", 12000, 7000, [], "vegan", ["breakfast", "fresh"], 1),
            ("SKU-SNK-01", "Peanut Butter Cookies", "Snacks", 13000, 7500, ["nuts", "gluten"], "veg", ["snack", "sweet"], 0),
        ]
        product_ids: dict[str, int] = {}
        for sku, name, cat, price, cost, allergens, diet, tags, perish in products:
            cur = conn.execute(
                """
                INSERT INTO products (sku, name, category, price_paise, cost_paise, allergens, dietary_type, tags, is_perishable)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sku, name, cat, price, cost, json.dumps(allergens), diet, json.dumps(tags), perish),
            )
            product_ids[sku] = int(cur.lastrowid)

        # 2. Inventory Batches (includes expired, last-day, multi-batch FEFO, limited stock, far-future)
        batches = [
            # Expired batch (must be excluded)
            ("SKU-DAI-01", "B-YOG-EXP", 5, base_date - timedelta(days=1), base_date - timedelta(days=6), "active"),
            # Multiple FEFO batches for Greek Yogurt
            ("SKU-DAI-01", "B-YOG-01", 8, base_date + timedelta(days=1), base_date - timedelta(days=4), "active"),
            ("SKU-DAI-01", "B-YOG-02", 10, base_date + timedelta(days=3), base_date - timedelta(days=2), "active"),
            # Last-day expiring (days_left == 0)
            ("SKU-DAI-02", "B-PAN-00", 6, base_date, base_date - timedelta(days=4), "active"),
            # Bakery expiring in 1 day
            ("SKU-BAK-01", "B-BRD-01", 7, base_date + timedelta(days=1), base_date - timedelta(days=2), "active"),
            # Limited stock batch (only 2 units, matched by >2 customers)
            ("SKU-PRO-01", "B-STR-02", 2, base_date + timedelta(days=2), base_date - timedelta(days=2), "active"),
            # Vegan / non-veg expiring in 2-3 days
            ("SKU-DEL-01", "B-CHK-02", 5, base_date + timedelta(days=2), base_date - timedelta(days=1), "active"),
            ("SKU-BEV-01", "B-JUC-03", 9, base_date + timedelta(days=3), base_date - timedelta(days=2), "active"),
            # Far-future non-urgent batch
            ("SKU-SNK-01", "B-COK-30", 20, base_date + timedelta(days=30), base_date - timedelta(days=5), "active"),
        ]
        batch_ids: dict[str, int] = {}
        for sku, code, qty, exp, rec, status in batches:
            cur = conn.execute(
                """
                INSERT INTO inventory_batches (product_id, batch_code, quantity, reserved_quantity, expiry_date, received_date, status)
                VALUES (?, ?, ?, 0, ?, ?, ?)
                """,
                (product_ids[sku], code, qty, exp.isoformat(), rec.isoformat(), status),
            )
            batch_ids[code] = int(cur.lastrowid)

        # 3. Customers (14 personas covering all core strategies & edge cases)
        customers = [
            # 1: Loyal full-price Dairy+Bakery buyer -> strong NOTIFY candidate
            ("Aarav Sharma", "aarav@example.in", "+91-9800000001", "gold", 620, ["Dairy", "Bakery"], ["breakfast"], [], "veg", 1, 2, None),
            # 2: Price-sensitive Dairy buyer -> strong DISCOUNT candidate
            ("Priya Nair", "priya@example.in", "+91-9800000002", "silver", 240, ["Dairy"], ["protein"], [], "any", 1, 2, None),
            # 3: Multi-product matcher (Dairy + Bakery + Produce) -> combined message
            ("Rohan Verma", "rohan@example.in", "+91-9800000003", "platinum", 950, ["Dairy", "Bakery", "Produce"], ["organic", "breakfast"], [], "veg", 1, 5, None),
            # 4: New customer (0 transactions)
            ("Meera Iyer", "meera@example.in", "+91-9800000004", "bronze", 0, ["Produce", "Beverages"], ["fresh"], [], "vegan", 1, 3, None),
            # 5: Opted-out customer
            ("Kabir Joshi", "kabir@example.in", "+91-9800000005", "gold", 400, ["Dairy"], ["breakfast"], [], "any", 0, 2, None),
            # 6: Dairy-allergic customer
            ("Ananya Rao", "ananya@example.in", "+91-9800000006", "silver", 180, ["Dairy", "Beverages"], ["fresh"], ["dairy"], "veg", 1, 1, None),
            # 7: Vegan customer (cannot receive non_veg Chicken Salad or veg Paneer/Yogurt)
            ("Devika Menon", "devika@example.in", "+91-9800000007", "gold", 510, ["Meat & Deli", "Produce"], ["organic"], [], "vegan", 1, 2, None),
            # 8: Recently contacted customer (within 3-day cooldown)
            ("Vikram Patel", "vikram@example.in", "+91-9800000008", "silver", 300, ["Dairy"], ["protein"], [], "any", 1, 4, (base_date - timedelta(days=1)).isoformat()),
            # 9: Non-matching Snacks-only customer
            ("Sneha Kulkarni", "sneha@example.in", "+91-9800000009", "bronze", 80, ["Snacks"], ["sweet"], [], "veg", 1, 6, None),
            # 10: Strawberry lover #1 (competes for 2-unit limited batch)
            ("Arjun Reddy", "arjun@example.in", "+91-9800000010", "silver", 210, ["Produce"], ["organic", "fruit"], [], "any", 1, 2, None),
            # 11: Strawberry lover #2 (competes for 2-unit limited batch)
            ("Neha Gupta", "neha@example.in", "+91-9800000011", "bronze", 90, ["Produce", "Beverages"], ["fruit"], [], "veg", 1, 1, None),
            # 12: Strawberry lover #3 (competes for 2-unit limited batch)
            ("Siddharth Bose", "siddharth@example.in", "+91-9800000012", "gold", 450, ["Produce"], ["organic"], [], "any", 1, 5, None),
            # 13: Meat & Deli regular with past ignored discount
            ("Karan Malhotra", "karan@example.in", "+91-9800000013", "silver", 190, ["Meat & Deli"], ["lunch", "protein"], [], "any", 1, 2, (base_date - timedelta(days=7)).isoformat()),
            # 14: Beverage & Bakery regular
            ("Pooja Deshmukh", "pooja@example.in", "+91-9800000014", "gold", 540, ["Beverages", "Bakery"], ["breakfast"], [], "veg", 1, 0, None),
        ]
        customer_ids: list[int] = []
        for name, email, phone, tier, pts, p_cats, p_tags, allergies, diet, opt_in, usual_day, last_c in customers:
            cur = conn.execute(
                """
                INSERT INTO customers (
                    name, email, phone, loyalty_tier, loyalty_points,
                    preferred_categories, preferred_tags, allergies, dietary_preference,
                    opt_in, usual_shopping_day, last_contacted_date, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name, email, phone, tier, pts,
                    json.dumps(p_cats), json.dumps(p_tags), json.dumps(allergies), diet,
                    opt_in, usual_day, last_c, created_ts,
                ),
            )
            customer_ids.append(int(cur.lastrowid))

        # 4. Daily Footfall (21 days up to base_date: Tue=1, Wed=2 are slow days)
        for offset in range(20, -1, -1):
            d = base_date - timedelta(days=offset)
            wd = d.weekday()
            if wd in (1, 2):
                visitors = 55 + rng.randint(0, 10)
                is_slow = 1
            elif wd in (5, 6):
                visitors = 155 + rng.randint(0, 20)
                is_slow = 0
            else:
                visitors = 100 + rng.randint(0, 15)
                is_slow = 0
            conn.execute(
                "INSERT INTO daily_footfall (date, weekday, visitor_count, is_slow_day) VALUES (?, ?, ?, ?)",
                (d.isoformat(), wd, visitors, is_slow),
            )

        # 5. Transactions with basket_id (excluding customer #4 Meera who is new)
        tx_rows: list[tuple[str, int, int, int, int, int, str]] = []
        basket_seq = 1

        def add_basket(cust_idx: int, days_ago: int, items: list[tuple[str, int, int]]) -> None:
            nonlocal basket_seq
            b_id = f"BSK-{basket_seq:04d}"
            basket_seq += 1
            d = base_date - timedelta(days=days_ago)
            cid = customer_ids[cust_idx]
            for sku, qty, disc_paise in items:
                pid = product_ids[sku]
                price = conn.execute("SELECT price_paise FROM products WHERE id = ?", (pid,)).fetchone()[0]
                tx_rows.append((b_id, cid, pid, qty, price, disc_paise, d.isoformat(), d.weekday()))

        # Aarav (idx 0): 6 full-price visits in 30d buying Dairy & Bakery
        for d_ago in (2, 5, 9, 13, 18, 24):
            add_basket(0, d_ago, [("SKU-DAI-01", 1, 0), ("SKU-BAK-01", 1, 0)])

        # Priya (idx 1): 4 discounted Dairy visits
        for d_ago in (3, 10, 17, 25):
            add_basket(1, d_ago, [("SKU-DAI-01", 1, 3600), ("SKU-DAI-02", 1, 2800)])

        # Rohan (idx 2): 5 mixed full-price visits across Dairy, Bakery, Produce
        for d_ago in (4, 8, 14, 20, 27):
            add_basket(2, d_ago, [("SKU-DAI-01", 1, 0), ("SKU-BAK-01", 1, 0), ("SKU-PRO-01", 1, 0)])

        # Arjun, Neha, Siddharth (idx 9, 10, 11): Produce buyers
        add_basket(9, 4, [("SKU-PRO-01", 1, 3000)])
        add_basket(10, 6, [("SKU-PRO-01", 1, 4000), ("SKU-BEV-01", 1, 0)])
        add_basket(11, 5, [("SKU-PRO-01", 1, 0)])

        # Karan (idx 12) & Pooja (idx 13)
        add_basket(12, 7, [("SKU-DEL-01", 1, 5000)])
        add_basket(13, 3, [("SKU-BEV-01", 2, 0), ("SKU-BAK-01", 1, 0)])
        add_basket(13, 11, [("SKU-BEV-01", 1, 0)])

        # Extra store-level velocity on Yogurt & Paneer over last 14 days
        for d_ago in (1, 3, 6, 9, 12):
            add_basket(5, d_ago, [("SKU-BEV-01", 1, 0)])
            add_basket(6, d_ago, [("SKU-PRO-02", 1, 0)])

        conn.executemany(
            """
            INSERT INTO transactions (basket_id, customer_id, product_id, quantity, unit_price_paise, discount_applied_paise, tx_date, weekday)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            tx_rows,
        )

        # 6. Historical completed DISCOUNT campaign outcomes (for discount_redemption_rate)
        past_run_date = (base_date - timedelta(days=7)).isoformat()
        cur = conn.execute(
            """
            INSERT INTO campaign_runs (run_date, budget_input_paise, manager_instruction, parsed_instruction_json, instruction_applied, created_at)
            VALUES (?, 50000, '', '{}', 1, ?)
            """,
            (past_run_date, f"{past_run_date}T09:00:00"),
        )
        past_run_id = int(cur.lastrowid)

        historical_outcomes = [
            # Priya redeemed a 20% discount
            (customer_ids[1], product_ids["SKU-DAI-01"], batch_ids["B-YOG-01"], "DISCOUNT", 20, 3600, "purchased"),
            # Karan ignored a 20% discount
            (customer_ids[12], product_ids["SKU-DEL-01"], batch_ids["B-CHK-02"], "DISCOUNT", 20, 5000, "ignored"),
            # Arjun had an expired 15% discount
            (customer_ids[9], product_ids["SKU-PRO-01"], batch_ids["B-STR-02"], "DISCOUNT", 15, 3000, "expired"),
        ]
        for cid, pid, bid, strat, val, cost_p, st in historical_outcomes:
            c_cur = conn.execute(
                """
                INSERT INTO campaigns (run_id, customer_id, total_offer_cost_paise, message_hook, message_draft, status, created_at, decided_at, simulated_at)
                VALUES (?, ?, ?, 'Historical offer', 'Historical draft', ?, ?, ?, ?)
                """,
                (past_run_id, cid, cost_p, st, f"{past_run_date}T09:00:00", f"{past_run_date}T09:05:00", f"{past_run_date}T18:00:00"),
            )
            camp_id = int(c_cur.lastrowid)
            p_row = conn.execute("SELECT price_paise, cost_paise FROM products WHERE id = ?", (pid,)).fetchone()
            conn.execute(
                """
                INSERT INTO campaign_items (
                    campaign_id, product_id, batch_id, quantity, strategy, offer_value,
                    offer_cost_paise, unit_price_paise, unit_cost_paise, expiry_date, valid_until,
                    llm_reason, final_decision_note, guardrail_status
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 'Historical seed', '', 'passed')
                """,
                (camp_id, pid, bid, strat, val, cost_p, p_row["price_paise"], p_row["cost_paise"], past_run_date, past_run_date),
            )
