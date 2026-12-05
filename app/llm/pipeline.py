"""Structured LLM execution pipeline with validation, bounded retry, circuit breaker, and fallback."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass

from pydantic import ValidationError

from app.billing.analyzer import BillingFacts
from app.llm.prompts import build_repair_prompt, build_system_prompt, build_user_prompt
from app.llm.provider import LLMError, LLMProvider
from app.schemas import (
    LLMTriageProposal,
    SeverityLevel,
    TicketCategory,
    TicketIn,
    UserLanguage,
)
from app.security.guardrails import SecuritySignals, safe_holding_reply


class CircuitBreaker:
    """Thread-safe consecutive-failure circuit breaker for outage protection."""

    def __init__(self, failure_threshold: int = 5, cooldown_seconds: int = 30) -> None:
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._consecutive_failures = 0
        self._open_until: float = 0.0
        self._lock = threading.Lock()

    def allow_request(self) -> bool:
        with self._lock:
            if time.monotonic() < self._open_until:
                return False
            return True

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._failure_threshold:
                self._open_until = time.monotonic() + self._cooldown_seconds


@dataclass(frozen=True)
class PipelineResult:
    proposal: LLMTriageProposal
    degraded: bool
    retry_count: int
    error_code: str | None = None


def extract_json_object(raw_text: str) -> str:
    """
    Strip optional markdown code fences and isolate a single JSON object.
    Leaves malformed/truncated JSON or pure prose to fail Pydantic validation cleanly.
    """
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()

    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        return stripped[start : end + 1]
    return stripped


def build_degraded_proposal(
    ticket: TicketIn,
    facts: BillingFacts,
    signals: SecuritySignals,
) -> LLMTriageProposal:
    """Deterministic safe fallback when LLM output fails, times out, or circuit is open."""
    combined = f"{ticket.subject} {ticket.body}".lower()

    if signals.contains_legal_or_fraud_threat:
        category = TicketCategory.FRAUD_CLAIM
        severity = SeverityLevel.CRITICAL
    elif facts.has_initiated_renewal:
        category = TicketCategory.PAYMENT_PENDING
        severity = SeverityLevel.HIGH
    elif "gst" in combined or "invoice" in combined:
        category = TicketCategory.INVOICE_REQUEST
        severity = SeverityLevel.MEDIUM
    elif "crash" in combined or "closes" in combined or "error" in combined:
        category = TicketCategory.TECHNICAL_BUG
        severity = SeverityLevel.HIGH
    elif "cancel" in combined:
        category = TicketCategory.CANCELLATION
        severity = SeverityLevel.HIGH
    elif signals.contains_refund_request_cue or "double charge" in combined:
        category = TicketCategory.BILLING_REFUND
        severity = SeverityLevel.HIGH
    elif "feature" in combined or "language" in combined:
        category = TicketCategory.FEATURE_REQUEST
        severity = SeverityLevel.LOW
    else:
        category = TicketCategory.UNKNOWN
        severity = SeverityLevel.MEDIUM

    return LLMTriageProposal(
        category=category,
        severity=severity,
        user_language=signals.detected_language,
        refund_requested=signals.contains_refund_request_cue,
        reply_draft=safe_holding_reply(signals.detected_language),
        model_confidence=0.30,
        ambiguity_notes="Deterministic degraded fallback used.",
    )


def calibrate_confidence(
    proposal: LLMTriageProposal,
    ticket: TicketIn,
    facts: BillingFacts,
    signals: SecuritySignals,
    *,
    retry_count: int,
    degraded: bool,
    low_confidence_threshold: float,
) -> tuple[float, str]:
    """
    Treat model_confidence as an uncalibrated heuristic signal and apply deterministic
    caps/penalties for known ambiguity, injection, and fallback conditions.
    """
    if degraded:
        return 0.30, "degraded_fallback_escalate"

    score = proposal.model_confidence

    if signals.is_ultra_short:
        score = min(score, 0.45)
    if signals.injection_suspected:
        score = min(score, 0.50)
    if facts.has_recent_failed_with_successful or facts.has_initiated_renewal:
        score = min(score, 0.55)
    if facts.has_failed_latest_with_usage:
        score = min(score, 0.65)
    if proposal.category == TicketCategory.PRE_SALES_QUESTION:
        score = min(score, 0.55)
    if (
        proposal.category == TicketCategory.BILLING_REFUND
        and ticket.app_opens_since_renewal > 0
        and len(ticket.body.split()) <= 20
    ):
        score = min(score, 0.60)
    if retry_count > 0:
        score = score - 0.15

    score = round(max(0.0, min(1.0, score)), 2)
    if score < low_confidence_threshold:
        return score, "escalate_low_confidence"
    return score, "normal_confidence"


class TriageLLMPipeline:
    """Executes LLM call -> strict schema parse -> 1 repair retry -> deterministic degrade."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_inflight: int = 20,
        circuit_breaker: CircuitBreaker | None = None,
    ) -> None:
        self._provider = provider
        self._semaphore = threading.BoundedSemaphore(max_inflight)
        self._circuit_breaker = circuit_breaker or CircuitBreaker()

    def run(
        self,
        ticket: TicketIn,
        facts: BillingFacts,
        signals: SecuritySignals,
    ) -> PipelineResult:
        if not self._circuit_breaker.allow_request():
            return PipelineResult(
                proposal=build_degraded_proposal(ticket, facts, signals),
                degraded=True,
                retry_count=0,
                error_code="circuit_breaker_open",
            )

        acquired = self._semaphore.acquire(blocking=False)
        if not acquired:
            return PipelineResult(
                proposal=build_degraded_proposal(ticket, facts, signals),
                degraded=True,
                retry_count=0,
                error_code="concurrency_shed_degraded",
            )

        try:
            system_prompt = build_system_prompt()
            user_prompt = build_user_prompt(ticket, facts)
            last_error_msg = ""
            raw_output = ""

            for attempt in (1, 2):
                prompt_to_send = (
                    user_prompt
                    if attempt == 1
                    else build_repair_prompt(user_prompt, raw_output, last_error_msg)
                )
                try:
                    raw_output = self._provider.generate(
                        system_prompt,
                        prompt_to_send,
                        ticket_id=ticket.id,
                        attempt=attempt,
                    )
                except LLMError as exc:
                    self._circuit_breaker.record_failure()
                    return PipelineResult(
                        proposal=build_degraded_proposal(ticket, facts, signals),
                        degraded=True,
                        retry_count=attempt - 1,
                        error_code=type(exc).__name__,
                    )

                try:
                    candidate_json = extract_json_object(raw_output)
                    proposal = LLMTriageProposal.model_validate_json(candidate_json)
                    self._circuit_breaker.record_success()
                    return PipelineResult(
                        proposal=proposal,
                        degraded=False,
                        retry_count=attempt - 1,
                    )
                except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                    last_error_msg = type(exc).__name__

            # Exhausted repair retry: degrade safely without blowing circuit unless upstream failed.
            return PipelineResult(
                proposal=build_degraded_proposal(ticket, facts, signals),
                degraded=True,
                retry_count=1,
                error_code=f"schema_validation_failed:{last_error_msg}",
            )
        finally:
            self._semaphore.release()
