"""Tests proving validate -> retry -> degrade schema resilience and circuit breaker."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm.provider import LLMTimeoutError, LLMUpstreamError, LiveLLMProvider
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


def test_wrong_data_types_trigger_retry_then_degrade(tmp_path: Path) -> None:
    wrong_types = json.dumps(
        {
            "category": "technical_bug",
            "severity": "high",
            "user_language": "en",
            "refund_requested": "yes",
            "reply_draft": 12345,
            "model_confidence": "high",
        }
    )
    valid_repair = json.dumps(
        {
            "category": "technical_bug",
            "severity": "high",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": "We are investigating the crash on your device.",
            "model_confidence": 0.90,
        }
    )

    # Retry succeeds after wrong-type response on attempt 1
    retry_provider = _SequenceProvider([wrong_types, valid_repair])
    client1 = TestClient(
        create_app(
            Settings(triage_mode="replay", db_path=str(tmp_path / "types_retry.db")),
            provider=retry_provider,
        )
    )
    r1 = client1.post("/triage", json=_sample_ticket())
    assert r1.status_code == 200
    b1 = TriageResponse.model_validate(r1.json())
    assert retry_provider.calls == 2
    assert b1.degraded is False
    assert b1.confidence == 0.75

    # Repeated wrong types (including stringified scalar "0.95" / "true" under StrictBool/StrictFloat)
    strict_wrong = json.dumps(
        {
            "category": "technical_bug",
            "severity": "high",
            "user_language": "en",
            "refund_requested": "true",
            "reply_draft": ["not", "a", "string"],
            "model_confidence": "0.95",
        }
    )
    degrade_provider = _SequenceProvider([wrong_types, strict_wrong])
    client2 = TestClient(
        create_app(
            Settings(triage_mode="replay", db_path=str(tmp_path / "types_degrade.db")),
            provider=degrade_provider,
        )
    )
    r2 = client2.post("/triage", json=_sample_ticket())
    assert r2.status_code == 200
    b2 = TriageResponse.model_validate(r2.json())
    assert degrade_provider.calls == 2
    assert b2.degraded is True
    assert b2.needs_human is True
    assert b2.confidence == 0.30


def test_concurrency_shedding_degrades_cleanly(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class _BlockingProvider:
        def __init__(self) -> None:
            self.calls = 0

        def generate(self, system_prompt: str, user_prompt: str, *, ticket_id: str, attempt: int) -> str:
            del system_prompt, user_prompt, ticket_id, attempt
            self.calls += 1
            entered.set()
            release.wait(timeout=5.0)
            return json.dumps(
                {
                    "category": "technical_bug",
                    "severity": "high",
                    "user_language": "en",
                    "refund_requested": False,
                    "reply_draft": "Investigating your crash report.",
                    "model_confidence": 0.90,
                }
            )

    provider = _BlockingProvider()
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "shed.db"),
        max_inflight_llm_calls=1,
    )
    client = TestClient(create_app(settings, provider=provider))
    base = _sample_ticket()
    t1 = dict(base, id="T-SHED-1")
    t2 = dict(base, id="T-SHED-2")

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut1 = pool.submit(client.post, "/triage", json=t1)
        assert entered.wait(timeout=3.0)

        # Second concurrent request must shed immediately into deterministic degradation
        resp2 = client.post("/triage", json=t2)
        assert resp2.status_code == 200
        body2 = TriageResponse.model_validate(resp2.json())
        assert body2.degraded is True
        assert body2.needs_human is True
        assert body2.confidence == 0.30
        assert provider.calls == 1

        release.set()
        resp1 = fut1.result(timeout=5.0)
        assert resp1.status_code == 200
        assert resp1.json()["degraded"] is False


def test_live_llm_provider_timeout_and_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    no_key = LiveLLMProvider(
        api_key=None,
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        timeout_seconds=5.0,
    )
    with pytest.raises(LLMUpstreamError, match="DHABA_LLM_API_KEY"):
        no_key.generate("sys", "usr", ticket_id="T-1", attempt=1)

    provider = LiveLLMProvider(
        api_key="test-key",
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        timeout_seconds=5.0,
    )

    class _TimeoutClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "Client", _TimeoutClient)
    with pytest.raises(LLMTimeoutError):
        provider.generate("sys", "usr", ticket_id="T-1", attempt=1)

    class _StatusClient:
        def __init__(self, status_code: int, payload: dict | None = None) -> None:
            self._status = status_code
            self._payload = payload or {}

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

        def post(self, *args, **kwargs):
            return httpx.Response(self._status, json=self._payload)

    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: _StatusClient(429))
    with pytest.raises(LLMUpstreamError, match="HTTP 429"):
        provider.generate("sys", "usr", ticket_id="T-1", attempt=1)

    ok_payload = {"choices": [{"message": {"content": '{"category":"unknown"}'}}]}
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: _StatusClient(200, ok_payload))
    assert provider.generate("sys", "usr", ticket_id="T-1", attempt=1) == '{"category":"unknown"}'
