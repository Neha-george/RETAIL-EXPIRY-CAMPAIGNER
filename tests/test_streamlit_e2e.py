"""End-to-end Streamlit AppTest verification across controls, tabs, and DB state."""

from datetime import timedelta
from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest

from src.db.connection import get_connection
from src.db.seed import DEFAULT_SEED_DATE


def test_streamlit_apptest_full_interactive_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "app_e2e.db"
    monkeypatch.setenv("RETAIL_DB_PATH", str(db_file))
    monkeypatch.setenv("LLM_API_KEY", "")

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    at = AppTest.from_file(app_path, default_timeout=15)
    at.run()
    assert not at.exception

    # 1. Run Campaign Agent (fallback mode)
    next(b for b in at.sidebar.button if b.label == "Run Campaign Agent").click().run()
    assert not at.exception
    assert any("complete:" in s.value for s in at.sidebar.success)

    # 2. Approve first campaign, then Simulate Purchase -> verify DB status = purchased
    approve_btns = [b for b in at.button if b.label == "Approve"]
    assert len(approve_btns) >= 2
    approve_btns[0].click().run()
    assert not at.exception

    pur_btns = [b for b in at.button if b.label == "Simulate Purchase"]
    assert len(pur_btns) >= 1
    pur_btns[0].click().run()
    assert not at.exception

    conn = get_connection(db_file)
    try:
        latest_run_id = conn.execute("SELECT MAX(id) FROM campaign_runs").fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM campaigns WHERE run_id = ? AND status = 'purchased'", (latest_run_id,)).fetchone()[0] == 1
    finally:
        conn.close()

    # 3. Approve next campaign, then Simulate Ignore -> verify DB status = ignored
    approve_btns = [b for b in at.button if b.label == "Approve"]
    approve_btns[0].click().run()
    ign_btns = [b for b in at.button if b.label == "Simulate Ignore"]
    assert len(ign_btns) >= 1
    ign_btns[0].click().run()
    assert not at.exception

    # 4. Reject next campaign -> verify DB status = rejected
    rej_btns = [b for b in at.button if b.label == "Reject"]
    assert len(rej_btns) >= 1
    rej_btns[0].click().run()
    assert not at.exception

    conn = get_connection(db_file)
    try:
        latest_run_id = conn.execute("SELECT MAX(id) FROM campaign_runs").fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM campaigns WHERE run_id = ? AND status = 'ignored'", (latest_run_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM campaigns WHERE run_id = ? AND status = 'rejected'", (latest_run_id,)).fetchone()[0] == 1
    finally:
        conn.close()

    # 5. Forward-only date check -> selecting earlier date shows error
    at.sidebar.date_input[0].set_value(DEFAULT_SEED_DATE - timedelta(days=1)).run()
    next(b for b in at.sidebar.button if b.label == "Run Campaign Agent").click().run()
    assert any("earlier than last run date" in e.value for e in at.sidebar.error)

    # 6. Reset Demo Data -> restores clean baseline & allows ₹0.00 budget run
    next(b for b in at.sidebar.button if b.label == "Reset Demo Data").click().run()
    assert any("reset" in s.value.lower() for s in at.sidebar.success)

    conn = get_connection(db_file)
    try:
        # After reset, only the 1 seeded historical purchased campaign remains
        assert conn.execute("SELECT COUNT(*) FROM campaigns WHERE status = 'purchased'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM campaign_runs").fetchone()[0] == 1
    finally:
        conn.close()

    at.sidebar.date_input[0].set_value(DEFAULT_SEED_DATE).run()
    at.sidebar.number_input[0].set_value(0.0).run()
    next(b for b in at.sidebar.button if b.label == "Run Campaign Agent").click().run()
    assert not at.exception
