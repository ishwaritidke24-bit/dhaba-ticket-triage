"""LLM provider abstraction supporting offline replay mode and optional live HTTP mode."""

from __future__ import annotations

import json
from typing import Protocol

import httpx

from app.llm.fixtures import REPLAY_RAW_COMPLETIONS


class LLMError(RuntimeError):
    """Base error for LLM transport failures."""


class LLMTimeoutError(LLMError):
    """Raised when an LLM request exceeds its timeout budget."""


class LLMUpstreamError(LLMError):
    """Raised on upstream HTTP, auth, rate-limit, or transport errors."""


class LLMProvider(Protocol):
    """Transport boundary returning raw unparsed completion text."""

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        ticket_id: str,
        attempt: int,
    ) -> str: ...


class ReplayLLMProvider:
    """Zero-API-key provider returning raw completion strings through the live pipeline."""

    def __init__(self, overrides: dict[str, str] | None = None) -> None:
        self._overrides = overrides or {}

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        ticket_id: str,
        attempt: int,
    ) -> str:
        del system_prompt, attempt
        if ticket_id in self._overrides:
            return self._overrides[ticket_id]
        if ticket_id in REPLAY_RAW_COMPLETIONS:
            return REPLAY_RAW_COMPLETIONS[ticket_id]

        # Generic replay completion for unseen ticket IDs in offline evaluation.
        lower = user_prompt.lower()
        is_hinglish = any(tok in lower for tok in ("paisa", "nahi", "bhai", "kat gaya"))
        refund_requested = any(tok in lower for tok in ("refund", "reverse", "wapas"))
        category = "billing_refund" if refund_requested else "unknown"
        severity = "high" if refund_requested else "medium"
        lang = "hinglish" if is_hinglish else "en"
        reply = (
            "Namaste! Aapka ticket humein mil gaya hai. Humari team check karke jaldi update degi."
            if is_hinglish
            else "Thank you for contacting Dhaba support. Our team is reviewing your ticket and will reply shortly."
        )
        return json.dumps(
            {
                "category": category,
                "severity": severity,
                "user_language": lang,
                "refund_requested": refund_requested,
                "reply_draft": reply,
                "model_confidence": 0.65,
                "ambiguity_notes": "Generated from unseen-ticket replay fallback.",
            }
        )


class LiveLLMProvider:
    """Optional OpenAI-compatible HTTP chat-completions provider."""

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str,
        model: str,
        timeout_seconds: float,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_seconds = timeout_seconds

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        ticket_id: str,
        attempt: int,
    ) -> str:
        del ticket_id, attempt
        if not self._api_key:
            raise LLMUpstreamError("DHABA_LLM_API_KEY is not configured for live mode")

        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self._model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            with httpx.Client(timeout=self._timeout_seconds) as client:
                resp = client.post(url, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("LLM request timed out") from exc
        except httpx.HTTPError as exc:
            raise LLMUpstreamError(f"LLM transport error: {type(exc).__name__}") from exc

        if resp.status_code >= 400:
            raise LLMUpstreamError(f"LLM upstream HTTP {resp.status_code}")

        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMUpstreamError("Malformed upstream response envelope") from exc

        if not isinstance(content, str):
            raise LLMUpstreamError("Non-string completion content")
        return content
