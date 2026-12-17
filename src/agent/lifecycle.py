"""Atomic campaign lifecycle: stale expiry, approve, reject, purchase & ignore."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime

from src.config import get_settings
from src.db.connection import transaction


def expire_stale_reservations(conn: sqlite3.Connection, today: date) -> int:
    """Expire past-due batches and approved campaigns, releasing stock and budget."""
    today_str = today.isoformat()
    now_ts = datetime.now().isoformat(timespec="seconds")
    expired_count = 0

    with transaction(conn, immediate=True):
        conn.execute(
            "UPDATE inventory_batches SET status = 'expired' "
            "WHERE status = 'active' AND expiry_date < ?",
            (today_str,),
        )

        stale_camps = conn.execute(
            """
            SELECT DISTINCT c.id, c.run_id, c.total_offer_cost_paise, r.run_date
            FROM campaigns c
            JOIN campaign_runs r ON r.id = c.run_id
            JOIN campaign_items ci ON ci.campaign_id = c.id
            JOIN inventory_batches b ON b.id = ci.batch_id
            WHERE c.status = 'approved'
              AND (ci.valid_until < ? OR b.expiry_date < ?)
            """,
            (today_str, today_str),
        ).fetchall()

        for sc in stale_camps:
            cid = int(sc["id"])
            items = conn.execute(
                "SELECT batch_id, quantity, strategy FROM campaign_items WHERE campaign_id = ?",
                (cid,),
            ).fetchall()
            for it in items:
                if it["strategy"] == "DISCOUNT":
                    conn.execute(
                        "UPDATE inventory_batches SET reserved_quantity = MAX(0, reserved_quantity - ?) WHERE id = ?",
                        (int(it["quantity"]), int(it["batch_id"])),
                    )
            conn.execute(
                "UPDATE daily_budget_ledger SET reserved_budget_paise = MAX(0, reserved_budget_paise - ?) WHERE date = ?",
                (int(sc["total_offer_cost_paise"]), sc["run_date"]),
            )
            conn.execute(
                "UPDATE campaigns SET status = 'expired', simulated_at = ? WHERE id = ?",
                (now_ts, cid),
            )
            conn.execute(
                "INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at) "
                "VALUES (?, ?, 'expire_stale', ?, ?, ?)",
                (int(sc["run_id"]), cid, f"camp:{cid}", json.dumps({"expired_on": today_str}), now_ts),
            )
            expired_count += 1

    return expired_count


def approve_campaign(conn: sqlite3.Connection, campaign_id: int, today: date) -> dict:
    """Atomically re-validate eligibility, stock, expiry & budget, then reserve."""
    settings = get_settings()
    today_str = today.isoformat()
    now_ts = datetime.now().isoformat(timespec="seconds")

    with transaction(conn, immediate=True):
        camp = conn.execute(
            """
            SELECT c.*, r.run_date
            FROM campaigns c
            JOIN campaign_runs r ON r.id = c.run_id
            WHERE c.id = ?
            """,
            (campaign_id,),
        ).fetchone()
        if camp is None:
            raise ValueError(f"Campaign #{campaign_id} not found.")
        if camp["status"] != "proposed":
            raise ValueError(f"Campaign #{campaign_id} is '{camp['status']}', not 'proposed'.")
        if camp["run_date"] != today_str:
            raise ValueError(f"Campaign #{campaign_id} is for {camp['run_date']}, not {today_str}.")

        cust = conn.execute(
            "SELECT * FROM customers WHERE id = ?", (camp["customer_id"],)
        ).fetchone()
        if cust is None or not cust["opt_in"]:
            raise ValueError("Customer is not opted in.")
        if cust["last_contacted_date"]:
            days_since = (today - date.fromisoformat(cust["last_contacted_date"])).days
            if days_since < settings.contact_cooldown_days:
                raise ValueError("Customer is within contact cooldown window.")

        items = conn.execute(
            "SELECT * FROM campaign_items WHERE campaign_id = ?", (campaign_id,)
        ).fetchall()
        actionable = [it for it in items if it["strategy"] != "NO_ACTION"]
        if not actionable:
            raise ValueError("Cannot approve a NO_ACTION-only campaign.")

        # Aggregate stock check per batch (reserved for DISCOUNT, unreserved for NOTIFY)
        req_reserved: dict[int, int] = defaultdict(int)
        req_unreserved: dict[int, int] = defaultdict(int)
        for it in actionable:
            if it["valid_until"] < today_str or it["expiry_date"] < today_str:
                raise ValueError(f"Item for batch #{it['batch_id']} is expired.")
            if it["strategy"] == "DISCOUNT":
                req_reserved[int(it["batch_id"])] += int(it["quantity"])
            else:
                req_unreserved[int(it["batch_id"])] += int(it["quantity"])

        for bid in set(req_reserved.keys()) | set(req_unreserved.keys()):
            batch = conn.execute(
                "SELECT * FROM inventory_batches WHERE id = ?", (bid,)
            ).fetchone()
            if batch is None or batch["status"] != "active" or batch["expiry_date"] < today_str:
                raise ValueError(f"Batch #{bid} is not active/unexpired.")
            unreserved = int(batch["quantity"]) - int(batch["reserved_quantity"])
            needed = req_reserved[bid] + req_unreserved[bid]
            if unreserved < needed:
                raise ValueError(f"Insufficient unreserved stock on batch #{bid}: {unreserved} < {needed}.")

        total_cost = sum(int(it["offer_cost_paise"]) for it in actionable)
        ledger = conn.execute(
            "SELECT * FROM daily_budget_ledger WHERE date = ?", (today_str,)
        ).fetchone()
        if ledger is None:
            raise ValueError(f"No daily budget ledger for {today_str}.")
        rem_budget = (
            int(ledger["allocated_budget_paise"])
            - int(ledger["reserved_budget_paise"])
            - int(ledger["spent_budget_paise"])
        )
        if total_cost > rem_budget:
            raise ValueError(f"Offer cost {total_cost}p exceeds remaining budget {rem_budget}p.")

        # Apply reservations
        for bid, qty in req_reserved.items():
            conn.execute(
                "UPDATE inventory_batches SET reserved_quantity = reserved_quantity + ? WHERE id = ?",
                (qty, bid),
            )
        if total_cost > 0:
            conn.execute(
                "UPDATE daily_budget_ledger SET reserved_budget_paise = reserved_budget_paise + ? WHERE date = ?",
                (total_cost, today_str),
            )
        if actionable:
            conn.execute(
                "UPDATE customers SET last_contacted_date = ? WHERE id = ?",
                (today_str, camp["customer_id"]),
            )
        conn.execute(
            "UPDATE campaigns SET status = 'approved', decided_at = ? WHERE id = ?",
            (now_ts, campaign_id),
        )
        conn.execute(
            "INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at) "
            "VALUES (?, ?, 'approve', ?, ?, ?)",
            (
                int(camp["run_id"]),
                campaign_id,
                f"camp:{campaign_id}",
                json.dumps({"reserved_budget_paise": total_cost, "reserved_batches": dict(req_reserved)}),
                now_ts,
            ),
        )

    return {"campaign_id": campaign_id, "status": "approved", "reserved_budget_paise": total_cost}


def reject_campaign(conn: sqlite3.Connection, campaign_id: int) -> None:
    """Reject a proposed campaign without reserving stock or budget."""
    now_ts = datetime.now().isoformat(timespec="seconds")
    with transaction(conn, immediate=True):
        row = conn.execute("SELECT run_id, status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise ValueError(f"Campaign #{campaign_id} not found.")
        if row["status"] != "proposed":
            raise ValueError(f"Campaign #{campaign_id} is '{row['status']}', not 'proposed'.")
        conn.execute(
            "UPDATE campaigns SET status = 'rejected', decided_at = ? WHERE id = ?",
            (now_ts, campaign_id),
        )
        conn.execute(
            "INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at) "
            "VALUES (?, ?, 'reject', ?, ?, ?)",
            (int(row["run_id"]), campaign_id, f"camp:{campaign_id}", json.dumps({"status": "rejected"}), now_ts),
        )


def simulate_purchase(conn: sqlite3.Connection, campaign_id: int, today: date) -> dict:
    """Atomic all-or-nothing purchase simulation for all actionable items in a campaign."""
    today_str = today.isoformat()
    now_ts = datetime.now().isoformat(timespec="seconds")

    with transaction(conn, immediate=True):
        camp = conn.execute(
            """
            SELECT c.*, r.run_date
            FROM campaigns c
            JOIN campaign_runs r ON r.id = c.run_id
            WHERE c.id = ?
            """,
            (campaign_id,),
        ).fetchone()
        if camp is None:
            raise ValueError(f"Campaign #{campaign_id} not found.")
        if camp["status"] != "approved":
            raise ValueError(f"Campaign #{campaign_id} is '{camp['status']}', not 'approved'.")

        items = conn.execute(
            "SELECT * FROM campaign_items WHERE campaign_id = ?", (campaign_id,)
        ).fetchall()
        actionable = [it for it in items if it["strategy"] != "NO_ACTION"]
        if not actionable:
            raise ValueError("Campaign has no actionable items (NO_ACTION cannot be purchased).")

        # Aggregate stock & expiry checks before ANY mutation
        agg_reserved: dict[int, int] = defaultdict(int)
        agg_unreserved: dict[int, int] = defaultdict(int)
        total_cost = 0
        total_paid_paise = 0

        for it in actionable:
            if it["valid_until"] < today_str or it["expiry_date"] < today_str:
                raise ValueError(f"Cannot redeem expired offer for batch #{it['batch_id']}.")
            bid = int(it["batch_id"])
            qty = int(it["quantity"])
            if it["strategy"] == "DISCOUNT":
                agg_reserved[bid] += qty
            else:
                agg_unreserved[bid] += qty
            cost_p = int(it["offer_cost_paise"])
            total_cost += cost_p
            total_paid_paise += int(it["unit_price_paise"]) * qty - cost_p

        all_bids = set(agg_reserved.keys()) | set(agg_unreserved.keys())
        for bid in all_bids:
            batch = conn.execute(
                "SELECT * FROM inventory_batches WHERE id = ?", (bid,)
            ).fetchone()
            if batch is None or batch["status"] != "active" or batch["expiry_date"] < today_str:
                raise ValueError(f"Batch #{bid} is not active or has expired.")
            res_need = agg_reserved[bid]
            unres_need = agg_unreserved[bid]
            unres_avail = int(batch["quantity"]) - int(batch["reserved_quantity"])
            if int(batch["reserved_quantity"]) < res_need:
                raise ValueError(f"Batch #{bid} reserved stock {batch['reserved_quantity']} < {res_need}.")
            if unres_avail < unres_need:
                raise ValueError(f"Batch #{bid} unreserved stock {unres_avail} < {unres_need}.")

        ledger = conn.execute(
            "SELECT * FROM daily_budget_ledger WHERE date = ?", (camp["run_date"],)
        ).fetchone()
        if ledger is None or int(ledger["reserved_budget_paise"]) < total_cost:
            raise ValueError("Insufficient reserved budget for purchase simulation.")

        # All checks passed -> mutate inventory, budget, transactions, points, campaign
        for bid in all_bids:
            res_need = agg_reserved[bid]
            total_need = res_need + agg_unreserved[bid]
            conn.execute(
                """
                UPDATE inventory_batches
                SET quantity = quantity - ?,
                    reserved_quantity = reserved_quantity - ?,
                    status = CASE WHEN quantity - ? <= 0 THEN 'depleted' ELSE status END
                WHERE id = ?
                """,
                (total_need, res_need, total_need, bid),
            )

        if total_cost > 0:
            conn.execute(
                """
                UPDATE daily_budget_ledger
                SET reserved_budget_paise = reserved_budget_paise - ?,
                    spent_budget_paise = spent_budget_paise + ?
                WHERE date = ?
                """,
                (total_cost, total_cost, camp["run_date"]),
            )

        basket_id = f"SIM-{campaign_id}-{today.strftime('%Y%m%d')}"
        for it in actionable:
            conn.execute(
                """
                INSERT INTO transactions (
                    basket_id, customer_id, product_id, batch_id,
                    quantity, unit_price_paise, discount_applied_paise, tx_date, weekday
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    basket_id,
                    camp["customer_id"],
                    it["product_id"],
                    it["batch_id"],
                    it["quantity"],
                    it["unit_price_paise"],
                    it["offer_cost_paise"],
                    today_str,
                    today.weekday(),
                ),
            )

        earned_pts = max(1, total_paid_paise // 1000)
        conn.execute(
            "UPDATE customers SET loyalty_points = loyalty_points + ? WHERE id = ?",
            (earned_pts, camp["customer_id"]),
        )
        conn.execute(
            "UPDATE campaigns SET status = 'purchased', simulated_at = ? WHERE id = ?",
            (now_ts, campaign_id),
        )
        conn.execute(
            "INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at) "
            "VALUES (?, ?, 'simulate_purchase', ?, ?, ?)",
            (
                int(camp["run_id"]),
                campaign_id,
                f"camp:{campaign_id}",
                json.dumps({"basket_id": basket_id, "spent_paise": total_cost, "points_earned": earned_pts}),
                now_ts,
            ),
        )

    return {"campaign_id": campaign_id, "status": "purchased", "basket_id": basket_id, "points_earned": earned_pts}


def simulate_ignore(conn: sqlite3.Connection, campaign_id: int) -> None:
    """Release reserved stock and budget when a customer ignores an approved offer."""
    now_ts = datetime.now().isoformat(timespec="seconds")
    with transaction(conn, immediate=True):
        camp = conn.execute(
            """
            SELECT c.*, r.run_date
            FROM campaigns c
            JOIN campaign_runs r ON r.id = c.run_id
            WHERE c.id = ?
            """,
            (campaign_id,),
        ).fetchone()
        if camp is None:
            raise ValueError(f"Campaign #{campaign_id} not found.")
        if camp["status"] != "approved":
            raise ValueError(f"Campaign #{campaign_id} is '{camp['status']}', not 'approved'.")

        items = conn.execute(
            "SELECT batch_id, quantity, strategy FROM campaign_items WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchall()
        for it in items:
            if it["strategy"] == "DISCOUNT":
                conn.execute(
                    "UPDATE inventory_batches SET reserved_quantity = MAX(0, reserved_quantity - ?) WHERE id = ?",
                    (int(it["quantity"]), int(it["batch_id"])),
                )
        if int(camp["total_offer_cost_paise"]) > 0:
            conn.execute(
                "UPDATE daily_budget_ledger SET reserved_budget_paise = MAX(0, reserved_budget_paise - ?) WHERE date = ?",
                (int(camp["total_offer_cost_paise"]), camp["run_date"]),
            )
        conn.execute(
            "UPDATE campaigns SET status = 'ignored', simulated_at = ? WHERE id = ?",
            (now_ts, campaign_id),
        )
        conn.execute(
            "INSERT INTO decision_logs (run_id, campaign_id, stage, entity_ref, payload_json, created_at) "
            "VALUES (?, ?, 'simulate_ignore', ?, ?, ?)",
            (int(camp["run_id"]), campaign_id, f"camp:{campaign_id}", json.dumps({"released_paise": int(camp["total_offer_cost_paise"])}), now_ts),
        )
