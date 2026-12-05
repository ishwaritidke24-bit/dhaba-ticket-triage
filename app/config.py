"""Runtime configuration for the Dhaba ticket triage service."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Immutable service configuration loaded from environment variables."""

    triage_mode: Literal["replay", "live"] = "replay"
    db_path: str = "./dhaba_triage.db"
    llm_api_key: str | None = None
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 12.0
    low_confidence_threshold: float = 0.70
    lease_ttl_seconds: int = 35
    max_inflight_llm_calls: int = 20
    circuit_breaker_threshold: int = 5
    circuit_breaker_cooldown_seconds: int = 30
    # Conservative default: do not invent Dhaba refund eligibility rules.
    # Can be enabled explicitly via config when business policy is confirmed.
    allow_unused_monthly_auto_refund: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        raw_mode = os.getenv("DHABA_TRIAGE_MODE", "replay").strip().lower()
        triage_mode: Literal["replay", "live"] = "live" if raw_mode == "live" else "replay"
        api_key = os.getenv("DHABA_LLM_API_KEY")
        if api_key is not None:
            api_key = api_key.strip() or None

        return cls(
            triage_mode=triage_mode,
            db_path=os.getenv("DHABA_DB_PATH", "./dhaba_triage.db"),
            llm_api_key=api_key,
            llm_base_url=os.getenv("DHABA_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            llm_model=os.getenv("DHABA_LLM_MODEL", "gpt-4o-mini"),
            llm_timeout_seconds=float(os.getenv("DHABA_LLM_TIMEOUT_SECONDS", "12.0")),
            low_confidence_threshold=float(os.getenv("DHABA_LOW_CONFIDENCE_THRESHOLD", "0.70")),
            lease_ttl_seconds=int(os.getenv("DHABA_LEASE_TTL_SECONDS", "35")),
            max_inflight_llm_calls=int(os.getenv("DHABA_MAX_INFLIGHT_LLM_CALLS", "20")),
            circuit_breaker_threshold=int(os.getenv("DHABA_CIRCUIT_BREAKER_THRESHOLD", "5")),
            circuit_breaker_cooldown_seconds=int(
                os.getenv("DHABA_CIRCUIT_BREAKER_COOLDOWN_SECONDS", "30")
            ),
            allow_unused_monthly_auto_refund=_parse_bool(
                os.getenv("DHABA_ALLOW_UNUSED_MONTHLY_AUTO_REFUND"),
                default=False,
            ),
        )
