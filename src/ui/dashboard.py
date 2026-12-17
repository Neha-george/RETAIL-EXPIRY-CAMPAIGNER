"""Dashboard UI tab: expiring stock, urgency, value at risk, footfall, and budget."""

from __future__ import annotations

import sqlite3
from datetime import date
import pandas as pd
import streamlit as st

from src.agent.filters import scan_expiring_batches
from src.agent.lifecycle import expire_stale_reservations
from src.agent.signals import allocate_fefo_demand_by_day, compute_weekday_factors
from src.config import format_inr


def fetch_dashboard_metrics(conn: sqlite3.Connection, today: date) -> dict:
    """Compute dashboard KPIs and expiring batch rows for today."""
    expire_stale_reservations(conn, today)
    batches = scan_expiring_batches(conn, today)
    wf = compute_weekday_factors(conn, today)
    exp_sales = allocate_fefo_demand_by_day(conn, batches, today, wf)

    total_avail = sum(int(b["available_stock"]) for b in batches)
    value_at_risk_paise = sum(
        int(b["available_stock"]) * int(b["price_paise"]) for b in batches
    )

    batch_rows: list[dict] = []
    for b in batches:
        exp_d = date.fromisoformat(b["expiry_date"])
        selling_days = (exp_d - today).days + 1
        avail = int(b["available_stock"])
        at_risk = max(0, avail - round(exp_sales.get(int(b["batch_id"]), 0.0)))
        urgency = round(
            min(1.0, 0.6 * (at_risk / max(avail, 1)) + 0.4 * (1.0 / selling_days)), 3
        )
        batch_rows.append(
            {
                "Product": b["product_name"],
                "Category": b["category"],
                "Batch": b["batch_code"],
                "Available": avail,
                "Reserved": int(b["reserved_quantity"]),
                "Expiry": b["expiry_date"],
                "Days Left": (exp_d - today).days,
                "At-Risk Units": at_risk,
                "Urgency": urgency,
                "Unit Price": format_inr(int(b["price_paise"])),
            }
        )

    ff_row = conn.execute(
        "SELECT visitor_count, is_slow_day FROM daily_footfall WHERE date = ?",
        (today.isoformat(),),
    ).fetchone()
    if ff_row:
        footfall_count = str(ff_row["visitor_count"])
        footfall_status = "Slow Weekday" if ff_row["is_slow_day"] else "Normal"
        footfall_label = f"{footfall_count} ({footfall_status})"
    else:
        footfall_count = "Est."
        footfall_status = "Slow Weekday" if wf.get(today.weekday(), 1.0) < 0.85 else "Normal"
        footfall_label = f"{footfall_status} ({footfall_count})"

    ledger = conn.execute(
        "SELECT * FROM daily_budget_ledger WHERE date = ?", (today.isoformat(),)
    ).fetchone()
    if ledger:
        alloc_p = int(ledger["allocated_budget_paise"])
        res_p = int(ledger["reserved_budget_paise"])
        spent_p = int(ledger["spent_budget_paise"])
        rem_p = alloc_p - res_p - spent_p
    else:
        alloc_p = res_p = spent_p = rem_p = 0

    return {
        "total_avail": total_avail,
        "value_at_risk_paise": value_at_risk_paise,
        "footfall_label": footfall_label,
        "footfall_count": footfall_count,
        "footfall_status": footfall_status,
        "allocated_paise": alloc_p,
        "reserved_paise": res_p,
        "spent_paise": spent_p,
        "remaining_paise": rem_p,
        "batch_rows": batch_rows,
    }


def _style_days_left(val: int) -> str:
    if val <= 0:
        return "color: #B91C1C; font-weight: 600;"
    if val <= 2:
        return "color: #B45309; font-weight: 600;"
    return "color: #15803D;"


def render_dashboard_tab(conn: sqlite3.Connection, today: date) -> None:
    """Render the Dashboard tab."""
    st.subheader("Store Inventory & Budget Overview")
    m = fetch_dashboard_metrics(conn, today)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Expiring Units Available", m["total_avail"])
    c2.metric("Value at Risk", format_inr(m["value_at_risk_paise"]))
    c3.metric("Today's Footfall", m["footfall_count"], delta=m["footfall_status"], delta_color="off")
    c4.metric("Budget Remaining", format_inr(m["remaining_paise"]))

    with st.container(border=True):
        st.markdown("**Daily Budget Utilisation**")
        b1, b2, b3, b4 = st.columns(4)
        b1.metric("Allocated Budget", format_inr(m["allocated_paise"]))
        b2.metric("Reserved (Pending)", format_inr(m["reserved_paise"]))
        b3.metric("Simulated Spend", format_inr(m["spent_paise"]))
        b4.metric("Remaining Budget", format_inr(m["remaining_paise"]))

        alloc = m["allocated_paise"]
        used = m["reserved_paise"] + m["spent_paise"]
        ratio = min(1.0, used / alloc) if alloc > 0 else 0.0
        st.progress(ratio, text=f"Committed + Spent: {int(round(ratio * 100))}% of daily budget")

    st.markdown("**Expiring Inventory Batches (FEFO Order)**")
    if m["batch_rows"]:
        df = pd.DataFrame(m["batch_rows"])
        styled = df.style.map(_style_days_left, subset=["Days Left"]).format({"Urgency": "{:.3f}"})
        st.dataframe(
            styled,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Product": st.column_config.TextColumn("Product", width="medium"),
                "Category": st.column_config.TextColumn("Category", width="small"),
                "Batch": st.column_config.TextColumn("Batch", width="small"),
                "Available": st.column_config.NumberColumn("Available", format="%d"),
                "Reserved": st.column_config.NumberColumn("Reserved", format="%d"),
                "Days Left": st.column_config.NumberColumn("Days Left", format="%d"),
                "At-Risk Units": st.column_config.NumberColumn("At-Risk", format="%d"),
                "Urgency": st.column_config.NumberColumn("Urgency", format="%.3f"),
            },
        )
    else:
        st.info("No active expiring batches found within the expiry window.")
