"""Streamlit entry point for Retail Expiry Campaigner (3-tab UI)."""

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
    st.set_page_config(page_title="Retail Expiry Campaigner", layout="wide")
    st.title("Retail Expiry Campaigner")

    conn = get_connection()
    try:
        _ensure_seeded(conn)

        with st.sidebar:
            st.header("Store Controls")
            today = st.date_input("Today (Simulation Date)", value=DEFAULT_SEED_DATE)
            budget_inr = st.number_input(
                "Daily Budget (₹)", min_value=0.0, value=500.0, step=50.0
            )
            instruction = st.text_area(
                "Manager Instruction (Optional)",
                placeholder="e.g. Clear dairy first, keep discounts low",
            )
            last_day_exc = st.checkbox(
                "Allow last-day price-floor exception (80% cost)", value=False
            )

            llm_client = _get_llm_client()
            if llm_client is None:
                st.info("No LLM_API_KEY in .env — running in labelled safe fallback mode.")
            else:
                st.caption(f"Live LLM configured: `{get_settings().llm_model}`")

            if st.button("Run Campaign Agent", type="primary", use_container_width=True):
                try:
                    budget_paise = int(round(budget_inr * 100))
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

            if st.button("Reset Demo Data", use_container_width=True):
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
