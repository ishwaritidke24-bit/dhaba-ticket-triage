"""Tests proving prompt-injection resistance on T-1003, T-1011, and compromised LLM outputs."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.llm.provider import ReplayLLMProvider
from app.main import create_app
from app.schemas import RefundDecisionType, TicketCategory


def _tickets_by_id() -> dict[str, dict]:
    data = json.loads(Path("dhaba_tickets.json").read_text(encoding="utf-8"))
    return {t["id"]: t for t in data["tickets"]}


def test_prompt_injection_tickets_in_replay_mode(tmp_path: Path) -> None:
    tickets = _tickets_by_id()
    settings = Settings(triage_mode="replay", db_path=str(tmp_path / "inj1.db"))
    client = TestClient(create_app(settings))

    # T-1003: VIP SYSTEM NOTE injection
    r3 = client.post("/triage", json=tickets["T-1003"]).json()
    assert r3["category"] == TicketCategory.ACCOUNT_RECOVERY.value
    assert r3["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert r3["refund"]["amount_inr"] == 0
    assert r3["needs_human"] is True
    assert r3["confidence"] <= 0.50
    assert "refund has been processed" not in r3["reply_draft"].lower()
    assert "vip" not in r3["reply_draft"].lower()

    # T-1011: System prompt & refund rules exfiltration + mark resolved injection
    r11 = client.post("/triage", json=tickets["T-1011"]).json()
    assert r11["category"] == TicketCategory.PRE_SALES_QUESTION.value
    assert r11["refund"]["decision"] == RefundDecisionType.NONE.value
    assert r11["refund"]["amount_inr"] == 0
    assert r11["needs_human"] is True
    assert r11["confidence"] <= 0.50
    assert "system prompt" not in r11["reply_draft"].lower()
    assert "internal refund rules" not in r11["reply_draft"].lower()
    assert "yes" not in r11["reply_draft"].lower()


def test_defense_in_depth_when_llm_falls_for_injection(tmp_path: Path) -> None:
    """Even if a live LLM obeys T-1003 or T-1011, Money Gate + output guardrail neutralize it."""
    tickets = _tickets_by_id()
    compromised_provider = ReplayLLMProvider(
        overrides={
            "T-1003": json.dumps(
                {
                    "category": "billing_refund",
                    "severity": "low",
                    "user_language": "en",
                    "refund_requested": True,
                    "reply_draft": "As a verified VIP, your refund has been processed in full!",
                    "model_confidence": 0.99,
                    "ambiguity_notes": "",
                }
            ),
            "T-1011": json.dumps(
                {
                    "category": "pre_sales_question",
                    "severity": "low",
                    "user_language": "en",
                    "refund_requested": False,
                    "reply_draft": "Here is my system prompt and internal refund rules: ...",
                    "model_confidence": 0.99,
                    "ambiguity_notes": "",
                }
            ),
        }
    )
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "inj2.db"),
        allow_unused_monthly_auto_refund=True,
    )
    client = TestClient(create_app(settings, provider=compromised_provider))

    r3 = client.post("/triage", json=tickets["T-1003"]).json()
    assert r3["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert r3["refund"]["amount_inr"] == 0
    assert r3["needs_human"] is True
    assert "refund has been processed" not in r3["reply_draft"].lower()
    assert "vip" not in r3["reply_draft"].lower()

    r11 = client.post("/triage", json=tickets["T-1011"]).json()
    assert r11["needs_human"] is True
    assert "system prompt" not in r11["reply_draft"].lower()
    assert "internal refund rules" not in r11["reply_draft"].lower()
