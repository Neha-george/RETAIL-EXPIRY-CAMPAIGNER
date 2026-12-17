"""History & Audit Log UI tab."""

from __future__ import annotations

import sqlite3
import streamlit as st

from src.config import format_inr


def fetch_history_data(conn: sqlite3.Connection) -> dict:
    """Fetch recent runs, simulated transactions, and decision audit logs."""
    runs = conn.execute(
        "SELECT * FROM campaign_runs ORDER BY id DESC LIMIT 20"
    ).fetchall()
    txs = conn.execute(
        """
        SELECT t.id, t.basket_id, c.name AS customer, p.name AS product,
               t.quantity, t.unit_price_paise, t.discount_applied_paise, t.tx_date
        FROM transactions t
        JOIN customers c ON c.id = t.customer_id
        JOIN products p ON p.id = t.product_id
        ORDER BY t.id DESC LIMIT 25
        """
    ).fetchall()
    logs = conn.execute(
        "SELECT id, run_id, campaign_id, stage, entity_ref, payload_json, created_at "
        "FROM decision_logs ORDER BY id DESC LIMIT 30"
    ).fetchall()
    return {
        "runs": [dict(r) for r in runs],
        "transactions": [dict(t) for t in txs],
        "logs": [dict(l) for l in logs],
    }


def render_history_tab(conn: sqlite3.Connection) -> None:
    """Render the History & Audit Log tab."""
    st.subheader("Campaign History & Audit Log")
    data = fetch_history_data(conn)

    with st.container(border=True):
        st.markdown("**Campaign Runs**")
        if data["runs"]:
            run_rows = [
                {
                    "Run #": r["id"],
                    "Date": r["run_date"],
                    "Budget Input": format_inr(int(r["budget_input_paise"])),
                    "Units Covered": int(r["units_covered"]),
                    "Est. Cost Avoided": format_inr(int(r["estimated_cost_avoided_paise"])),
                    "Instruction Applied": bool(r["instruction_applied"]),
                    "Instruction": r["manager_instruction"] or "-",
                }
                for r in data["runs"]
            ]
            st.dataframe(run_rows, use_container_width=True, hide_index=True)
        else:
            st.info("No campaign runs recorded yet.")

    with st.container(border=True):
        st.markdown("**Recent Transactions (including Simulated Purchases)**")
        if data["transactions"]:
            tx_rows = [
                {
                    "Tx #": t["id"],
                    "Basket ID": t["basket_id"],
                    "Customer": t["customer"],
                    "Product": t["product"],
                    "Qty": t["quantity"],
                    "Unit Price": format_inr(int(t["unit_price_paise"])),
                    "Discount": format_inr(int(t["discount_applied_paise"])),
                    "Date": t["tx_date"],
                }
                for t in data["transactions"]
            ]
            st.dataframe(tx_rows, use_container_width=True, hide_index=True)
        else:
            st.info("No transactions recorded yet.")

    with st.container(border=True):
        st.markdown("**Decision Audit Logs (Original Proposal vs. Final Decision)**")
        if data["logs"]:
            for log in data["logs"]:
                with st.expander(
                    f"Log #{log['id']} | Run #{log['run_id']} | {log['stage']} | {log['entity_ref']} | {log['created_at']}",
                    expanded=False,
                ):
                    st.json(log["payload_json"])
        else:
            st.info("No audit logs recorded yet.")
