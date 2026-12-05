"""End-to-end triage orchestration combining AI pipeline, Money Gate, guardrails, and idempotency."""

from __future__ import annotations

import logging
import time
import uuid

from app.billing.analyzer import analyze_billing
from app.billing.policy_engine import RefundPolicyEngine
from app.config import Settings
from app.llm.pipeline import CircuitBreaker, TriageLLMPipeline, calibrate_confidence
from app.llm.provider import LLMProvider, LiveLLMProvider, ReplayLLMProvider
from app.logging_utils import get_logger, log_triage_event
from app.schemas import (
    RefundDecisionType,
    TicketCategory,
    TicketIn,
    TriageResponse,
    UserLanguage,
)
from app.security.guardrails import guard_reply_draft, scan_ticket_input
from app.storage.repository import (
    ClaimStatus,
    StaleFenceError,
    TriageRepository,
    compute_payload_hash,
)

# Categories that inherently require human action/investigation even at high confidence.
_HUMAN_REQUIRED_CATEGORIES = frozenset(
    {
        TicketCategory.FRAUD_CLAIM,
        TicketCategory.PAYMENT_PENDING,
        TicketCategory.CANCELLATION,
        TicketCategory.ACCOUNT_RECOVERY,
        TicketCategory.INVOICE_REQUEST,
        TicketCategory.PRE_SALES_QUESTION,
        TicketCategory.TECHNICAL_BUG,
        TicketCategory.UNKNOWN,
    }
)


class TicketInFlightError(RuntimeError):
    """Raised when a duplicate request arrives while the ticket lease is still active."""


class TicketPayloadConflictError(RuntimeError):
    """Raised when the same ticket_id is resubmitted with a different payload."""


def build_provider(settings: Settings) -> LLMProvider:
    if settings.triage_mode == "live":
        return LiveLLMProvider(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            timeout_seconds=settings.llm_timeout_seconds,
        )
    return ReplayLLMProvider()


class TriageService:
    """Coordinates idempotency, LLM pipeline, Money Gate, guardrails, and safe logging."""

    def __init__(
        self,
        settings: Settings,
        *,
        provider: LLMProvider | None = None,
        repository: TriageRepository | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository or TriageRepository(
            settings.db_path, lease_ttl_seconds=settings.lease_ttl_seconds
        )
        self.provider = provider or build_provider(settings)
        self.logger = logger or get_logger()
        self.circuit_breaker = CircuitBreaker(
            failure_threshold=settings.circuit_breaker_threshold,
            cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
        )
        self.pipeline = TriageLLMPipeline(
            self.provider,
            max_inflight=settings.max_inflight_llm_calls,
            circuit_breaker=self.circuit_breaker,
        )
        self.policy_engine = RefundPolicyEngine(
            allow_unused_monthly_auto_refund=settings.allow_unused_monthly_auto_refund,
            is_purchase_already_refunded=self.repository.is_purchase_refunded,
        )

    def triage(self, ticket: TicketIn) -> TriageResponse:
        started = time.perf_counter()
        request_id = str(uuid.uuid4())
        payload_hash = compute_payload_hash(ticket.model_dump(mode="json"))

        claim = self.repository.claim_ticket(ticket.id, payload_hash)
        if claim.status == ClaimStatus.ALREADY_COMPLETED:
            assert claim.stored_response is not None
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            log_triage_event(
                self.logger,
                event="triage_idempotent_replay",
                request_id=request_id,
                ticket_id=ticket.id,
                mode=self.settings.triage_mode,
                category=claim.stored_response.category.value,
                severity=claim.stored_response.severity.value,
                needs_human=claim.stored_response.needs_human,
                refund_decision=claim.stored_response.refund.decision.value,
                refund_amount_inr=claim.stored_response.refund.amount_inr,
                idempotent_replay=True,
                latency_ms=latency_ms,
            )
            return claim.stored_response

        if claim.status == ClaimStatus.IN_FLIGHT:
            log_triage_event(
                self.logger,
                logging.WARNING,
                event="triage_in_flight_conflict",
                request_id=request_id,
                ticket_id=ticket.id,
                mode=self.settings.triage_mode,
            )
            raise TicketInFlightError(f"Ticket {ticket.id} is currently being processed")

        if claim.status == ClaimStatus.PAYLOAD_CONFLICT:
            log_triage_event(
                self.logger,
                logging.WARNING,
                event="triage_payload_conflict",
                request_id=request_id,
                ticket_id=ticket.id,
                mode=self.settings.triage_mode,
            )
            raise TicketPayloadConflictError(
                f"Ticket {ticket.id} was previously submitted with a different payload"
            )

        assert claim.attempt_token is not None
        attempt_token = claim.attempt_token

        try:
            facts = analyze_billing(ticket)
            signals = scan_ticket_input(ticket)
            pipeline_res = self.pipeline.run(ticket, facts, signals)

            confidence, confidence_action = calibrate_confidence(
                pipeline_res.proposal,
                ticket,
                facts,
                signals,
                retry_count=pipeline_res.retry_count,
                degraded=pipeline_res.degraded,
                low_confidence_threshold=self.settings.low_confidence_threshold,
            )

            refund = self.policy_engine.evaluate(
                ticket,
                facts,
                pipeline_res.proposal,
                signals,
                confidence=confidence,
                low_confidence_threshold=self.settings.low_confidence_threshold,
                degraded=pipeline_res.degraded,
            )

            effective_language = (
                UserLanguage.HINGLISH
                if signals.detected_language == UserLanguage.HINGLISH
                else pipeline_res.proposal.user_language
            )
            safe_reply, guardrail_triggered = guard_reply_draft(
                pipeline_res.proposal.reply_draft,
                refund,
                effective_language,
            )

            needs_human = (
                pipeline_res.degraded
                or confidence < self.settings.low_confidence_threshold
                or signals.injection_suspected
                or signals.contains_legal_or_fraud_threat
                or guardrail_triggered
                or refund.decision == RefundDecisionType.PENDING_HUMAN_REVIEW
                or pipeline_res.proposal.category in _HUMAN_REQUIRED_CATEGORIES
                or facts.has_failed_latest_with_usage
            )

            preliminary = TriageResponse(
                ticket_id=ticket.id,
                category=pipeline_res.proposal.category,
                severity=pipeline_res.proposal.severity,
                refund=refund,
                reply_draft=safe_reply,
                needs_human=needs_human,
                confidence=confidence,
                confidence_action=confidence_action,
                degraded=pipeline_res.degraded,
                idempotent_replay=False,
            )

            final_response = self.repository.complete_ticket(
                ticket.id,
                attempt_token,
                preliminary,
            )

            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            log_triage_event(
                self.logger,
                event="triage_completed",
                request_id=request_id,
                ticket_id=ticket.id,
                mode=self.settings.triage_mode,
                attempt_token=attempt_token,
                category=final_response.category.value,
                severity=final_response.severity.value,
                needs_human=final_response.needs_human,
                refund_decision=final_response.refund.decision.value,
                refund_amount_inr=final_response.refund.amount_inr,
                confidence=final_response.confidence,
                confidence_action=final_response.confidence_action,
                degraded=final_response.degraded,
                retry_count=pipeline_res.retry_count,
                injection_suspected=signals.injection_suspected,
                error_code=pipeline_res.error_code,
                latency_ms=latency_ms,
            )
            return final_response
        except StaleFenceError:
            log_triage_event(
                self.logger,
                logging.WARNING,
                event="triage_stale_fence_aborted",
                request_id=request_id,
                ticket_id=ticket.id,
                attempt_token=attempt_token,
            )
            raise TicketInFlightError(f"Ticket {ticket.id} lease was superseded by another worker")
        except Exception as exc:
            self.repository.mark_failed(ticket.id, attempt_token)
            log_triage_event(
                self.logger,
                logging.ERROR,
                event="triage_failed",
                request_id=request_id,
                ticket_id=ticket.id,
                attempt_token=attempt_token,
                error_code=type(exc).__name__,
            )
            raise
