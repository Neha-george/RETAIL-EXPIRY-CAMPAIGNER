"""Expiry scanning, customer eligibility, and product safety/relevance filters."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

from src.config import get_settings


def scan_expiring_batches(
    conn: sqlite3.Connection,
    today: date,
    expiry_window_days: int | None = None,
) -> list[dict]:
    """Return active batches expiring within [today, today + window], sorted FEFO.

    Excludes already-expired batches (expiry_date < today) and batches with 0 available units.
    """
    window = (
        expiry_window_days
        if expiry_window_days is not None
        else get_settings().expiry_window_days
    )
    max_date = (today + timedelta(days=window)).isoformat()
    today_str = today.isoformat()

    rows = conn.execute(
        """
        SELECT
            b.id AS batch_id,
            b.product_id,
            b.batch_code,
            b.quantity,
            b.reserved_quantity,
            (b.quantity - b.reserved_quantity) AS available_stock,
            b.expiry_date,
            p.sku,
            p.name AS product_name,
            p.category,
            p.price_paise,
            p.cost_paise,
            p.allergens,
            p.dietary_type,
            p.tags
        FROM inventory_batches b
        JOIN products p ON p.id = b.product_id
        WHERE b.status = 'active'
          AND b.expiry_date >= ?
          AND b.expiry_date <= ?
          AND (b.quantity - b.reserved_quantity) > 0
        ORDER BY b.expiry_date ASC, b.id ASC
        """,
        (today_str, max_date),
    ).fetchall()
    return [dict(r) for r in rows]


def filter_eligible_customers(
    conn: sqlite3.Connection,
    today: date,
    cooldown_days: int | None = None,
) -> list[dict]:
    """Filter customers by opt-in, contact cooldown, and no active campaign today."""
    cd = (
        cooldown_days
        if cooldown_days is not None
        else get_settings().contact_cooldown_days
    )
    today_str = today.isoformat()

    rows = conn.execute(
        """
        SELECT c.*
        FROM customers c
        WHERE c.opt_in = 1
          AND NOT EXISTS (
              SELECT 1 FROM campaigns camp
              JOIN campaign_runs r ON r.id = camp.run_id
              WHERE camp.customer_id = c.id
                AND r.run_date = ?
                AND camp.status IN ('approved', 'purchased')
          )
        ORDER BY c.id ASC
        """,
        (today_str,),
    ).fetchall()

    eligible: list[dict] = []
    for r in rows:
        cust = dict(r)
        last_c = cust.get("last_contacted_date")
        if last_c is not None:
            last_date = date.fromisoformat(last_c)
            if (today - last_date).days < cd:
                continue
        eligible.append(cust)
    return eligible


def _dietary_compatible(customer_diet: str, product_diet: str) -> bool:
    if customer_diet == "vegan":
        return product_diet == "vegan"
    if customer_diet == "veg":
        return product_diet in ("veg", "vegan")
    return True


def is_product_safe_and_relevant(
    conn: sqlite3.Connection,
    customer: dict,
    product: dict,
    today: date,
) -> bool:
    """Check allergen/dietary safety and product/category relevance (history <= today)."""
    cust_allergies = set(json.loads(customer["allergies"]))
    prod_allergens = set(json.loads(product["allergens"]))
    if cust_allergies & prod_allergens:
        return False

    if not _dietary_compatible(customer["dietary_preference"], product["dietary_type"]):
        return False

    pref_cats = set(json.loads(customer["preferred_categories"]))
    pref_tags = set(json.loads(customer["preferred_tags"]))
    prod_tags = set(json.loads(product["tags"]))

    if product["category"] in pref_cats or (pref_tags & prod_tags):
        return True

    # Check 90-day purchase history for this product or category (date <= today)
    since_90d = (today - timedelta(days=90)).isoformat()
    today_str = today.isoformat()
    row = conn.execute(
        """
        SELECT 1
        FROM transactions t
        JOIN products p ON p.id = t.product_id
        WHERE t.customer_id = ?
          AND t.tx_date >= ?
          AND t.tx_date <= ?
          AND (t.product_id = ? OR p.category = ?)
        LIMIT 1
        """,
        (customer["id"], since_90d, today_str, product["product_id"], product["category"]),
    ).fetchone()
    return row is not None
