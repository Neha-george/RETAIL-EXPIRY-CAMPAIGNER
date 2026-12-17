"""End-to-end Streamlit AppTest verification across controls and all 3 tabs."""

from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest


def test_streamlit_apptest_full_interactive_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "app_e2e.db"
    monkeypatch.setenv("RETAIL_DB_PATH", str(db_file))
    monkeypatch.setenv("LLM_API_KEY", "")

    app_path = Path(__file__).resolve().parent.parent / "app.py"
    at = AppTest.from_file(app_path, default_timeout=15)
    at.run()
    assert not at.exception

    # Run Campaign Agent (fallback mode without API key)
    run_btn = next(b for b in at.sidebar.button if b.label == "Run Campaign Agent")
    run_btn.click().run()
    assert not at.exception
    assert any("complete:" in s.value for s in at.sidebar.success)

    # Approve first proposed campaign in Campaign Generator tab
    approve_btns = [b for b in at.button if b.label == "Approve"]
    assert len(approve_btns) >= 1
    approve_btns[0].click().run()
    assert not at.exception

    # Simulate Purchase on approved campaign
    pur_btns = [b for b in at.button if b.label == "Simulate Purchase"]
    assert len(pur_btns) >= 1
    pur_btns[0].click().run()
    assert not at.exception

    # Reset Demo Data & run with ₹0.00 budget
    reset_btn = next(b for b in at.sidebar.button if b.label == "Reset Demo Data")
    reset_btn.click().run()
    assert not at.exception
    assert any("reset" in s.value.lower() for s in at.sidebar.success)

    budget_input = at.sidebar.number_input[0]
    budget_input.set_value(0.0).run()
    run_btn = next(b for b in at.sidebar.button if b.label == "Run Campaign Agent")
    run_btn.click().run()
    assert not at.exception
