"""Smoke tests for Step 4 & Step 7: 3-tab Streamlit UI helpers."""

import sqlite3

from src.agent.orchestrator import run_core_campaign
from src.db.seed import DEFAULT_SEED_DATE
from src.ui.campaigns import fetch_latest_run, fetch_run_campaigns
from src.ui.dashboard import fetch_dashboard_metrics
from src.ui.history import fetch_history_data
import app as app_module


def test_ui_helpers_read_generated_campaigns(seeded_conn: sqlite3.Connection) -> None:
    assert fetch_latest_run(seeded_conn) is not None
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        instruction_text="",
        llm_client=None,
    )
    latest = fetch_latest_run(seeded_conn)
    assert latest is not None
    assert latest["id"] == res["run_id"]

    campaigns = fetch_run_campaigns(seeded_conn, res["run_id"])
    assert len(campaigns) == res["campaigns_created"]
    assert all("items" in c and len(c["items"]) >= 1 for c in campaigns)
    assert all(c["decision_source"] == "fallback" for c in campaigns)


def test_dashboard_and_history_fetchers(seeded_conn: sqlite3.Connection) -> None:
    dash = fetch_dashboard_metrics(seeded_conn, DEFAULT_SEED_DATE)
    assert dash["total_avail"] > 0
    assert dash["value_at_risk_paise"] > 0
    assert len(dash["batch_rows"]) > 0

    hist = fetch_history_data(seeded_conn)
    assert len(hist["runs"]) >= 1
    assert len(hist["transactions"]) >= 1


def test_app_module_imports_cleanly() -> None:
    assert callable(app_module.main)
    assert callable(app_module._ensure_seeded)
