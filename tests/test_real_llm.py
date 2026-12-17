"""Live LLM contextual appropriateness test (skipped unless RUN_REAL_LLM=1 and key set)."""

from __future__ import annotations

import os
import sqlite3
import pytest

from src.agent.orchestrator import run_core_campaign
from src.config import get_settings
from src.db.seed import DEFAULT_SEED_DATE
from src.llm.client import OpenAILLMClient


def _real_llm_enabled() -> bool:
    s = get_settings()
    return (
        os.getenv("RUN_REAL_LLM", "0") == "1"
        and bool(s.llm_api_key)
        and s.llm_api_key != "your-api-key-here"
    )


@pytest.mark.real_llm
@pytest.mark.skipif(
    not _real_llm_enabled(),
    reason="Live LLM test skipped: set RUN_REAL_LLM=1 and valid LLM_API_KEY in .env",
)
def test_real_llm_contextual_strategy_selection(seeded_conn: sqlite3.Connection) -> None:
    client = OpenAILLMClient()
    res = run_core_campaign(
        seeded_conn,
        today=DEFAULT_SEED_DATE,
        budget_input_paise=50000,
        instruction_text="Clear dairy first, keep discounts low",
        llm_client=client,
    )
    assert res["campaigns_created"] >= 3
    logs = seeded_conn.execute(
        "SELECT payload_json FROM decision_logs WHERE run_id = ?", (res["run_id"],)
    ).fetchall()
    assert any('"decision_source": "llm"' in r["payload_json"] for r in logs)
