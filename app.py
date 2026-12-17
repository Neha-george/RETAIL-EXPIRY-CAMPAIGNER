"""Streamlit entry point for Retail Expiry Campaigner (Store Operations UI)."""

from __future__ import annotations

import streamlit as st

from src.agent.orchestrator import run_core_campaign
from src.config import get_settings
from src.db.connection import get_connection
from src.db.schema import init_db
from src.db.seed import DEFAULT_SEED_DATE, reset_database, seed_database
from src.llm.client import OpenAILLMClient
from src.ui.campaigns import render_campaigns_tab
from src.ui.dashboard import render_dashboard_tab
from src.ui.history import render_history_tab

_OPS_CSS = """
<style>
    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
    }
    h1, h2, h3 {
        color: #172B4D;
        letter-spacing: -0.01em;
    }
    .stButton > button {
        border-radius: 6px;
        font-weight: 500;
    }
    [data-testid="stMetric"] {
        background-color: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-radius: 6px;
        padding: 12px 16px;
    }
    [data-testid="stMetricLabel"] {
        color: #64748B;
        font-size: 0.85rem;
    }
    [data-testid="stMetricValue"] {
        color: #172B4D;
        font-size: 1.5rem;
    }
    .ops-subtitle {
        color: #64748B;
        font-size: 0.95rem;
        margin-top: -0.5rem;
        margin-bottom: 1rem;
    }
    .ops-badge {
        display: inline-block;
        padding: 2px 8px;
        border-radius: 4px;
        font-size: 0.75rem;
        font-weight: 600;
        border: 1px solid transparent;
    }
    .badge-success { background: #DCFCE7; color: #15803D; border-color: #BBF7D0; }
    .badge-info    { background: #DBEAFE; color: #1D4ED8; border-color: #BFDBFE; }
    .badge-warning { background: #FEF3C7; color: #B45309; border-color: #FDE68A; }
    .badge-danger  { background: #FEE2E2; color: #B91C1C; border-color: #FECACA; }
    .badge-neutral { background: #F1F5F9; color: #475569; border-color: #E2E8F0; }
</style>
"""


def _ensure_seeded(conn) -> None:
    init_db(conn)
    count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    if count == 0:
        seed_database(conn, base_date=DEFAULT_SEED_DATE)


def _get_llm_client() -> OpenAILLMClient | None:
    settings = get_settings()
    if not settings.llm_api_key or settings.llm_api_key == "your-api-key-here":
        return None
    return OpenAILLMClient()


def main() -> None:
    st.set_page_config(
        page_title="Retail Expiry Campaigner | Store Operations",
        page_icon=":material/storefront:",
        layout="wide",
    )
    st.markdown(_OPS_CSS, unsafe_allow_html=True)
    st.title("Retail Expiry Campaigner")
    st.markdown(
        '<p class="ops-subtitle">Perishable inventory clearance and promotional margin protection</p>',
        unsafe_allow_html=True,
    )

    conn = get_connection()
    try:
        _ensure_seeded(conn)

        with st.sidebar:
            st.subheader("Store Controls")

            st.caption("Schedule & Budget")
            today = st.date_input("Today (Simulation Date)", value=DEFAULT_SEED_DATE)
            budget_inr = st.number_input(
                "Daily Budget (₹)", min_value=0.0, value=500.0, step=50.0
            )

            st.divider()
            st.caption("Campaign Guidance & Rules")
            instruction = st.text_area(
                "Manager Instruction (Optional)",
                placeholder="e.g. Clear dairy first, keep discounts low",
                height=80,
            )
            last_day_exc = st.checkbox(
                "Allow last-day price-floor exception (80% cost)", value=False
            )

            st.divider()
            st.caption("AI Engine Status")
            llm_client = _get_llm_client()
            if llm_client is None:
                st.info("No LLM_API_KEY in .env: running in labelled safe fallback mode.")
            else:
                st.caption(f"Live LLM configured: `{get_settings().llm_model}`")

            st.divider()
            if st.button("Run Campaign Agent", type="primary", use_container_width=True):
                try:
                    budget_paise = int(round(budget_inr * 100))
                    with st.spinner("Evaluating expiring stock and customer signals..."):
                        res = run_core_campaign(
                            conn,
                            today=today,
                            budget_input_paise=budget_paise,
                            instruction_text=instruction,
                            llm_client=llm_client,
                            allow_last_day_floor_exception=last_day_exc,
                        )
                    st.success(
                        f"Run #{res['run_id']} complete: {res['campaigns_created']} customer campaigns generated."
                    )
                except ValueError as exc:
                    st.error(str(exc))

            if st.button("Reset Demo Data", type="secondary", use_container_width=True):
                reset_database(conn, base_date=DEFAULT_SEED_DATE)
                st.success("Demo database reset to initial seeded state.")

        tab_dash, tab_camp, tab_hist = st.tabs(
            ["Dashboard", "Campaign Generator", "History & Audit"]
        )
        with tab_dash:
            render_dashboard_tab(conn, today)
        with tab_camp:
            render_campaigns_tab(conn, today=today)
        with tab_hist:
            render_history_tab(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
