"""Interactive Campaign Generator UI view (Step 7)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
import streamlit as st

from src.agent.lifecycle import (
    approve_campaign,
    reject_campaign,
    simulate_ignore,
    simulate_purchase,
)
from src.config import format_inr


def fetch_latest_run(conn: sqlite3.Connection) -> dict | None:
    """Return the most recent campaign_runs row or None."""
    row = conn.execute(
        "SELECT * FROM campaign_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def fetch_run_campaigns(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    """Return customer campaigns with their per-product items and decision source."""
    camps = conn.execute(
        """
        SELECT c.*, cu.name AS customer_name, cu.loyalty_tier
        FROM campaigns c
        JOIN customers cu ON cu.id = c.customer_id
        WHERE c.run_id = ?
        ORDER BY c.total_offer_cost_paise DESC, c.id ASC
        """,
        (run_id,),
    ).fetchall()

    results: list[dict] = []
    for camp in camps:
        d = dict(camp)
        items = conn.execute(
            """
            SELECT ci.*, p.name AS product_name, p.category, b.batch_code
            FROM campaign_items ci
            JOIN products p ON p.id = ci.product_id
            JOIN inventory_batches b ON b.id = ci.batch_id
            WHERE ci.campaign_id = ?
            ORDER BY ci.id ASC
            """,
            (d["id"],),
        ).fetchall()
        d["items"] = [dict(it) for it in items]

        log_row = conn.execute(
            "SELECT payload_json FROM decision_logs WHERE campaign_id = ? ORDER BY id DESC LIMIT 1",
            (d["id"],),
        ).fetchone()
        d["decision_source"] = (
            json.loads(log_row["payload_json"]).get("decision_source", "unknown")
            if log_row
            else "unknown"
        )
        results.append(d)
    return results


def render_campaigns_tab(conn: sqlite3.Connection, today: date | None = None) -> None:
    """Render the interactive Campaign Generator tab."""
    st.subheader("Campaign Generator")
    latest_run = fetch_latest_run(conn)
    if latest_run is None:
        st.info("Click **Run Campaign Agent** in the sidebar to generate proposals.")
        return

    sim_today = today if today is not None else date.fromisoformat(latest_run["run_date"])
    campaigns = fetch_run_campaigns(conn, latest_run["id"])
    sim_purchases = sum(1 for c in campaigns if c["status"] == "purchased")

    m1, m2, m3 = st.columns(3)
    m1.metric(
        "Estimated Promotional Cost Avoided",
        format_inr(int(latest_run["estimated_cost_avoided_paise"])),
    )
    m2.metric("Units Covered", int(latest_run["units_covered"]))
    m3.metric("Simulated Purchases", sim_purchases)
    st.caption(
        "Estimate compares against a flat 25% discount under identical budget, stock & eligibility constraints "
        "(assumes NOTIFY recipients buy without a discount; not realized profit)."
    )

    if latest_run["manager_instruction"]:
        if latest_run["instruction_applied"]:
            st.success(f"Manager instruction applied: `{latest_run['parsed_instruction_json']}`")
        else:
            st.warning("Manager instruction was **not applied** (parsing/validation failed or no LLM key).")

    if not campaigns:
        st.warning("No matching customer-product opportunities found for this run.")
        return

    strategies = sorted({it["strategy"] for c in campaigns for it in c["items"]})
    selected_strats = st.multiselect("Filter by Strategy", options=strategies, default=strategies)

    for camp in campaigns:
        visible_items = [it for it in camp["items"] if it["strategy"] in selected_strats]
        if not visible_items:
            continue

        with st.container(border=True):
            cols = st.columns([3, 2, 2])
            cols[0].markdown(
                f"**{camp['customer_name']}** (ID `{camp['customer_id']}` · {camp['loyalty_tier'].title()})"
            )
            cols[1].markdown(f"Total Offer Cost: **{format_inr(camp['total_offer_cost_paise'])}**")
            cols[2].markdown(f"Source: `{camp['decision_source']}` · Status: `{camp['status']}`")

            for it in visible_items:
                offer_txt = (
                    f"{it['offer_value']}% OFF ({format_inr(it['offer_cost_paise'])})"
                    if it["strategy"] == "DISCOUNT"
                    else format_inr(it["offer_cost_paise"])
                )
                st.markdown(
                    f"- **{it['product_name']}** (`{it['batch_code']}`, exp `{it['expiry_date']}`, qty `{it['quantity']}`): "
                    f"**{it['strategy']}** — {offer_txt} · Guardrail: `{it['guardrail_status']}`"
                )
                st.caption(f"LLM Reason: {it['llm_reason']}")
                if it["final_decision_note"]:
                    st.caption(f"Final Decision Note: {it['final_decision_note']}")

            if camp["message_draft"]:
                with st.expander("Combined On-Screen Message Draft", expanded=False):
                    st.code(camp["message_draft"], language="text")

            cid = int(camp["id"])
            has_actionable = any(it["strategy"] != "NO_ACTION" for it in camp["items"])
            if camp["status"] == "proposed" and has_actionable:
                b1, b2, _ = st.columns([1, 1, 4])
                if b1.button("Approve", key=f"app_{cid}"):
                    try:
                        approve_campaign(conn, cid, sim_today)
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
                if b2.button("Reject", key=f"rej_{cid}"):
                    try:
                        reject_campaign(conn, cid)
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
            elif camp["status"] == "approved":
                b1, b2, _ = st.columns([1.4, 1.4, 3.2])
                if has_actionable and b1.button("Simulate Purchase", key=f"pur_{cid}"):
                    try:
                        simulate_purchase(conn, cid, sim_today)
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
                if b2.button("Simulate Ignore", key=f"ign_{cid}"):
                    try:
                        simulate_ignore(conn, cid)
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
