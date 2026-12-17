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

    # Price floor multipliers (integer percentage of cost_paise, rounded upwards)
    standard_floor_pct: int = 105  # 1.05x cost
    last_day_floor_pct: int = 80   # 0.80x cost on expiry day when exception enabled
    allow_last_day_floor_exception: bool = False  # Disabled by default

    # Baseline comparison
    baseline_flat_discount_pct: int = 25


def get_settings() -> Settings:
    """Return current Settings instance reading dynamic environment overrides."""
    return Settings(
        db_path=Path(os.getenv("RETAIL_DB_PATH", str(DEFAULT_DB_PATH))),
        llm_api_key=os.getenv("LLM_API_KEY", ""),
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
        llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
    )


def compute_unit_floor_paise(
    cost_paise: int,
    days_left: int,
    allow_last_day_floor_exception: bool = False,
) -> int:
    """Compute minimum unit floor in paise, rounded upwards (ceiling)."""
    settings = get_settings()
    floor_pct = (
        settings.last_day_floor_pct
        if (days_left == 0 and allow_last_day_floor_exception)
        else settings.standard_floor_pct
    )
    return (cost_paise * floor_pct + 99) // 100


def compute_discount_paise(total_price_paise: int, discount_pct: int) -> int:
    """Compute quantity-aware discount amount in paise using half-up rounding."""
    return (total_price_paise * discount_pct + 50) // 100


def format_inr(paise: int) -> str:
    """Format integer paise as ₹X.XX."""
    sign = "-" if paise < 0 else ""
    abs_p = abs(int(paise))
    return f"{sign}₹{abs_p // 100}.{abs_p % 100:02d}"
