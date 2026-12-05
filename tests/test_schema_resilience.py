"""Tests proving validate -> retry -> degrade schema resilience and circuit breaker."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.llm.provider import LLMTimeoutError
from app.main import create_app
from app.schemas import TicketCategory, TriageResponse


def _sample_ticket() -> dict:
    data = json.loads(Path("dhaba_tickets.json").read_text(encoding="utf-8"))
    return data["tickets"][1]  # T-1002


class _SequenceProvider:
    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def generate(self, system_prompt: str, user_prompt: str, *, ticket_id: str, attempt: int) -> str:
        del system_prompt, user_prompt, ticket_id, attempt
        self.calls += 1
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_prose_then_valid_repair_retry(tmp_path: Path) -> None:
    provider = _SequenceProvider(
        [
            "Sure! Here is the analysis: the app is crashing on Android 13.",
            json.dumps(
                {
                    "category": "technical_bug",
                    "severity": "high",
                    "user_language": "en",
                    "refund_requested": False,
                    "reply_draft": "We are investigating the crash on Redmi Note 12.",
                    "model_confidence": 0.90,
                    "ambiguity_notes": "",
                }
            ),
        ]
    )
    settings = Settings(triage_mode="replay", db_path=str(tmp_path / "retry.db"))
    client = TestClient(create_app(settings, provider=provider))
    resp = client.post("/triage", json=_sample_ticket())
    assert resp.status_code == 200
    body = TriageResponse.model_validate(resp.json())
    assert provider.calls == 2
    assert body.degraded is False
    assert body.category == TicketCategory.TECHNICAL_BUG
    # Confidence penalized by 0.15 for requiring retry
    assert body.confidence == 0.75


def test_truncated_json_and_invented_category_degrade_cleanly(tmp_path: Path) -> None:
    bad_category = json.dumps(
        {
            "category": "android_crash_refund_magic",
            "severity": "high",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": "Sorry about the crash.",
            "model_confidence": 0.9,
        }
    )
    provider = _SequenceProvider(['{"category": "technical_bug", "sever', bad_category])
    settings = Settings(triage_mode="replay", db_path=str(tmp_path / "degrade.db"))
    client = TestClient(create_app(settings, provider=provider))
    resp = client.post("/triage", json=_sample_ticket())
    assert resp.status_code == 200
    body = TriageResponse.model_validate(resp.json())
    assert provider.calls == 2
    assert body.degraded is True
    assert body.needs_human is True
    assert body.confidence == 0.30
    assert body.confidence_action == "degraded_fallback_escalate"
    assert body.category == TicketCategory.TECHNICAL_BUG


def test_markdown_fenced_json_is_accepted(tmp_path: Path) -> None:
    valid = json.dumps(
        {
            "category": "technical_bug",
            "severity": "high",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": "We are looking into the Android 13 crash.",
            "model_confidence": 0.91,
        }
    )
    provider = _SequenceProvider([f"```json\n{valid}\n```"])
    settings = Settings(triage_mode="replay", db_path=str(tmp_path / "fence.db"))
    client = TestClient(create_app(settings, provider=provider))
    resp = client.post("/triage", json=_sample_ticket())
    assert resp.status_code == 200
    body = resp.json()
    assert body["degraded"] is False
    assert provider.calls == 1


def test_circuit_breaker_opens_on_repeated_timeouts(tmp_path: Path) -> None:
    provider = _SequenceProvider(
        [LLMTimeoutError("timeout 1"), LLMTimeoutError("timeout 2"), "should_not_be_called"]
    )
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "cb.db"),
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=60,
    )
    client = TestClient(create_app(settings, provider=provider))
    base = _sample_ticket()

    for idx in range(3):
        t = dict(base)
        t["id"] = f"T-CB-{idx}"
        resp = client.post("/triage", json=t)
        assert resp.status_code == 200
        assert resp.json()["degraded"] is True

    # 3rd call was short-circuited by open circuit breaker
    assert provider.calls == 2
