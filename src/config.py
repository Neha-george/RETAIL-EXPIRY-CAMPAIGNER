"""Application configuration and business constants (all money in integer paise)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "retail.db"


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings and business thresholds."""

    db_path: Path = Path(os.getenv("RETAIL_DB_PATH", str(DEFAULT_DB_PATH)))

    # LLM configuration
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
    llm_model: str = os.getenv("LLM_MODEL", "gpt-4o-mini")
    llm_temperature: float = 0.1
    llm_batch_size: int = 10
    llm_timeout_seconds: float = 25.0

    # Business rules
    expiry_window_days: int = 5
    contact_cooldown_days: int = 3
    max_discount_pct: int = 50
    prefer_low_discount_cap_pct: int = 15
    max_loyalty_points: int = 400
    point_cash_value_paise: int = 25  # ₹0.25 per point

    # Price floor multipliers (integer percentage of cost_paise, always enforced)
    standard_floor_pct: int = 105  # 1.05x cost
    last_day_floor_pct: int = 80   # 0.80x cost on expiry day (days_left == 0)

    # Baseline comparison
    baseline_flat_discount_pct: int = 25


def get_settings() -> Settings:
    """Return current Settings instance."""
    return Settings()


def format_inr(paise: int) -> str:
    """Format integer paise as ₹X.XX."""
    sign = "-" if paise < 0 else ""
    abs_p = abs(int(paise))
    return f"{sign}₹{abs_p // 100}.{abs_p % 100:02d}"
