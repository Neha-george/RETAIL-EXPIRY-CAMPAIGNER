"""Deterministic signal engine with day-by-day FEFO demand allocation."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

from src.agent.filters import is_product_safe_and_relevant
from src.config import compute_unit_floor_paise, get_settings
from src.models import CustomerSignalContext, ProductOfferSignal


def compute_weekday_factors(conn: sqlite3.Connection, today: date) -> dict[int, float]:
    """Compute weekday demand multipliers from daily_footfall (date <= today).

    Requires >= 2 historical observations for a weekday; otherwise defaults to 1.0.
    """
    rows = conn.execute(
        "SELECT weekday, visitor_count FROM daily_footfall WHERE date <= ?",
        (today.isoformat(),),
    ).fetchall()
    if not rows:
        return {wd: 1.0 for wd in range(7)}

    overall_avg = sum(r["visitor_count"] for r in rows) / len(rows)
    if overall_avg <= 0:
        return {wd: 1.0 for wd in range(7)}

    by_wd: dict[int, list[int]] = defaultdict(list)
    for r in rows:
        by_wd[int(r["weekday"])].append(int(r["visitor_count"]))

    factors: dict[int, float] = {}
    for wd in range(7):
        obs = by_wd.get(wd, [])
        if len(obs) < 2:
            factors[wd] = 1.0
        else:
            raw = (sum(obs) / len(obs)) / overall_avg
            factors[wd] = max(0.5, min(1.5, raw))
    return factors


def allocate_fefo_demand_by_day(
    conn: sqlite3.Connection,
    batches: list[dict],
    today: date,
    weekday_factors: dict[int, float],
) -> dict[int, float]:
    """Allocate expected product demand day-by-day across batches in FEFO order.

    Demand on day d can only be allocated to batches with expiry_date >= d.
    Returns {batch_id: expected_normal_sales_before_expiry}.
    """
    since_14d = (today - timedelta(days=14)).isoformat()
    today_str = today.isoformat()

    by_product: dict[int, list[dict]] = defaultdict(list)
    for b in batches:
        by_product[int(b["product_id"])].append(b)

    expected_by_batch: dict[int, float] = {int(b["batch_id"]): 0.0 for b in batches}

    for prod_id, prod_batches in by_product.items():
        prod_batches.sort(key=lambda x: (x["expiry_date"], x["batch_id"]))
        sold_row = conn.execute(
            """
            SELECT COALESCE(SUM(quantity), 0) AS qty
            FROM transactions
            WHERE product_id = ? AND tx_date > ? AND tx_date <= ?
            """,
            (prod_id, since_14d, today_str),
        ).fetchone()
        base_daily_rate = int(sold_row["qty"]) / 14.0
        if base_daily_rate <= 0:
            continue

        remaining_cap = {
            int(b["batch_id"]): float(b["available_stock"]) for b in prod_batches
        }
        max_exp = max(date.fromisoformat(b["expiry_date"]) for b in prod_batches)
        total_days = (max_exp - today).days + 1

        for offset in range(total_days):
            d = today + timedelta(days=offset)
            d_str = d.isoformat()
            day_demand = base_daily_rate * weekday_factors.get(d.weekday(), 1.0)
            for b in prod_batches:
                if day_demand <= 0:
                    break
                if b["expiry_date"] < d_str:
                    continue
                bid = int(b["batch_id"])
                cap = remaining_cap[bid]
                if cap <= 0:
                    continue
                take = min(cap, day_demand)
                expected_by_batch[bid] += take
                remaining_cap[bid] -= take
                day_demand -= take

    return expected_by_batch


def build_customer_signal_contexts(
    conn: sqlite3.Connection,
    today: date,
    batches: list[dict],
    eligible_customers: list[dict],
    allow_last_day_floor_exception: bool = False,
    max_products_per_customer: int = 3,
) -> list[CustomerSignalContext]:
    """Compute store-visit, product-specific, and FEFO urgency signals per customer."""
    settings = get_settings()
    today_str = today.isoformat()
    since_30d = (today - timedelta(days=30)).isoformat()
    since_14d = (today - timedelta(days=14)).isoformat()

    weekday_factors = compute_weekday_factors(conn, today)
    expected_by_batch = allocate_fefo_demand_by_day(conn, batches, today, weekday_factors)

    # Check today's slow-day status
    ff_row = conn.execute(
        "SELECT is_slow_day FROM daily_footfall WHERE date = ?", (today_str,)
    ).fetchone()
    is_today_slow = bool(ff_row["is_slow_day"]) if ff_row else (weekday_factors.get(today.weekday(), 1.0) < 0.85)

    # Precompute 14d sales per product
    prod_14d_sales: dict[int, int] = {}
    for b in batches:
        pid = int(b["product_id"])
        if pid not in prod_14d_sales:
            row = conn.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM transactions WHERE product_id = ? AND tx_date > ? AND tx_date <= ?",
                (pid, since_14d, today_str),
            ).fetchone()
            prod_14d_sales[pid] = int(row[0])

    tier_map = {"bronze": 0.25, "silver": 0.50, "gold": 0.75, "platinum": 1.00}
    contexts: list[CustomerSignalContext] = []

    for cust in eligible_customers:
        cid = int(cust["id"])

        # Store-level visits & recency (date <= today)
        store_row = conn.execute(
            """
            SELECT
                COUNT(DISTINCT basket_id) AS visits_30d,
                MAX(tx_date) AS last_tx
            FROM transactions
            WHERE customer_id = ? AND tx_date > ? AND tx_date <= ?
            """,
            (cid, since_30d, today_str),
        ).fetchone()
        store_visits_30d = int(store_row["visits_30d"])

        all_tx_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_txs,
                SUM(CASE WHEN discount_applied_paise = 0 THEN 1 ELSE 0 END) AS full_price_txs,
                MAX(tx_date) AS last_tx
            FROM transactions
            WHERE customer_id = ? AND tx_date <= ?
            """,
            (cid, today_str),
        ).fetchone()
        total_txs = int(all_tx_row["total_txs"])
        is_new = total_txs == 0
        overall_fp_ratio = (
            round(int(all_tx_row["full_price_txs"]) / total_txs, 3)
            if total_txs > 0
            else None
        )
        store_recency_days = (
            (today - date.fromisoformat(all_tx_row["last_tx"])).days
            if all_tx_row["last_tx"]
            else 999
        )

        # Historical completed DISCOUNT redemption rate (date <= today)
        disc_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_disc,
                SUM(CASE WHEN c.status = 'purchased' THEN 1 ELSE 0 END) AS purchased_cnt,
                SUM(CASE WHEN c.status IN ('ignored', 'expired') THEN 1 ELSE 0 END) AS ignored_cnt
            FROM campaign_items ci
            JOIN campaigns c ON c.id = ci.campaign_id
            JOIN campaign_runs r ON r.id = c.run_id
            WHERE c.customer_id = ?
              AND r.run_date <= ?
              AND ci.strategy = 'DISCOUNT'
              AND c.status IN ('purchased', 'ignored', 'expired')
            """,
            (cid, today_str),
        ).fetchone()
        past_disc_total = int(disc_row["total_disc"])
        past_disc_purch = int(disc_row["purchased_cnt"] or 0)
        past_disc_ign = int(disc_row["ignored_cnt"] or 0)
        disc_redemption_rate = (
            round(past_disc_purch / past_disc_total, 3) if past_disc_total > 0 else None
        )

        loyalty_score = tier_map.get(cust["loyalty_tier"], 0.25)
        freq_score = min(1.0, store_visits_30d / 6.0)
        fp_base = overall_fp_ratio if overall_fp_ratio is not None else 0.50
        heuristic_fp_likelihood = round(
            0.55 * fp_base + 0.25 * freq_score + 0.20 * loyalty_score, 3
        )

        pref_cats = set(json.loads(cust["preferred_categories"]))
        pref_tags = set(json.loads(cust["preferred_tags"]))

        # Match relevant batches (FEFO: keep earliest batch per product for this customer)
        seen_products: set[int] = set()
        matched_signals: list[ProductOfferSignal] = []

        for b in batches:
            pid = int(b["product_id"])
            if pid in seen_products:
                continue
            if not is_product_safe_and_relevant(conn, cust, b, today):
                continue
            seen_products.add(pid)

            exp_date = date.fromisoformat(b["expiry_date"])
            days_left = (exp_date - today).days
            selling_days_left = days_left + 1
            avail = int(b["available_stock"])
            exp_sales = round(expected_by_batch.get(int(b["batch_id"]), 0.0))
            at_risk = max(0, avail - exp_sales)
            urgency = round(
                min(1.0, 0.6 * (at_risk / max(avail, 1)) + 0.4 * (1.0 / selling_days_left)),
                3,
            )

            floor_paise = compute_unit_floor_paise(
                int(b["cost_paise"]),
                days_left=days_left,
                allow_last_day_floor_exception=allow_last_day_floor_exception,
            )
            price_paise = int(b["price_paise"])
            max_safe_disc = max(
                0,
                min(
                    settings.max_discount_pct,
                    int(((price_paise - floor_paise) * 100) // price_paise),
                ),
            )

            # Product-specific & category-level purchase signals (date <= today)
            p_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS p_30d,
                    SUM(CASE WHEN discount_applied_paise = 0 THEN 1 ELSE 0 END) AS p_fp,
                    MAX(tx_date) AS p_last
                FROM transactions
                WHERE customer_id = ? AND product_id = ? AND tx_date > ? AND tx_date <= ?
                """,
                (cid, pid, since_30d, today_str),
            ).fetchone()
            p_30d = int(p_row["p_30d"])
            p_recency = (
                (today - date.fromisoformat(p_row["p_last"])).days
                if p_row["p_last"]
                else 999
            )
            p_fp_ratio = (
                round(int(p_row["p_fp"]) / p_30d, 3)
                if p_30d > 0
                else overall_fp_ratio
            )

            c_row = conn.execute(
                """
                SELECT COUNT(*) AS c_30d
                FROM transactions t
                JOIN products p ON p.id = t.product_id
                WHERE t.customer_id = ? AND p.category = ? AND t.tx_date > ? AND t.tx_date <= ?
                """,
                (cid, b["category"], since_30d, today_str),
            ).fetchone()
            c_30d = int(c_row["c_30d"])
            prod_tags = set(json.loads(b["tags"]))
            affinity = round(
                min(
                    1.0,
                    0.5 * min(1.0, p_30d / 3.0)
                    + 0.3 * min(1.0, c_30d / 4.0)
                    + (0.2 if b["category"] in pref_cats else 0.0)
                    + (0.1 if (prod_tags & pref_tags) else 0.0),
                ),
                3,
            )

            matched_signals.append(
                ProductOfferSignal(
                    product_id=pid,
                    product_name=b["product_name"],
                    category=b["category"],
                    batch_id=int(b["batch_id"]),
                    batch_code=b["batch_code"],
                    expiry_date=exp_date,
                    selling_days_left=selling_days_left,
                    available_stock=avail,
                    unit_price_paise=price_paise,
                    unit_cost_paise=int(b["cost_paise"]),
                    unit_floor_paise=floor_paise,
                    max_safe_discount_pct=max_safe_disc,
                    units_sold_14d=prod_14d_sales[pid],
                    heuristic_expected_normal_sales=exp_sales,
                    at_risk_units=at_risk,
                    urgency_score=urgency,
                    product_purchases_30d=p_30d,
                    product_recency_days=p_recency,
                    product_full_price_ratio=p_fp_ratio,
                    category_purchases_30d=c_30d,
                    product_affinity_score=affinity,
                )
            )

        if not matched_signals:
            continue

        matched_signals.sort(
            key=lambda s: (s.urgency_score, s.product_affinity_score), reverse=True
        )
        contexts.append(
            CustomerSignalContext(
                customer_id=cid,
                loyalty_tier=cust["loyalty_tier"],
                loyalty_points=int(cust["loyalty_points"]),
                usual_shopping_day=int(cust["usual_shopping_day"]),
                is_today_slow_weekday=is_today_slow,
                matches_usual_day=(today.weekday() == int(cust["usual_shopping_day"])),
                store_visits_30d=store_visits_30d,
                store_recency_days=store_recency_days,
                is_new_customer=is_new,
                overall_full_price_ratio=overall_fp_ratio,
                heuristic_full_price_likelihood=heuristic_fp_likelihood,
                past_discount_offers_30d=past_disc_total,
                past_discount_purchases_30d=past_disc_purch,
                past_discount_ignores_30d=past_disc_ign,
                discount_redemption_rate=disc_redemption_rate,
                products=matched_signals[:max_products_per_customer],
            )
        )

    return contexts
