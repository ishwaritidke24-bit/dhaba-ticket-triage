"""Deterministic Money Gate: refund authorization strictly outside the LLM."""

from __future__ import annotations

from collections.abc import Callable

from app.billing.analyzer import BillingFacts
from app.schemas import (
    LLMTriageProposal,
    RefundDecision,
    RefundDecisionType,
    TicketCategory,
    TicketIn,
)
from app.security.guardrails import SecuritySignals


class RefundPolicyEngine:
    """
    Computes RefundDecision strictly from trusted BillingFacts and deterministic rules.

    By default (`allow_unused_monthly_auto_refund=False`), Dhaba's unconfirmed refund
    eligibility rules are NOT invented: eligible-looking refund requests identify the exact
    candidate purchase deterministically while holding for human approval (`amount_inr=0`).
    """

    def __init__(
        self,
        *,
        allow_unused_monthly_auto_refund: bool = False,
        is_purchase_already_refunded: Callable[[str], bool] | None = None,
    ) -> None:
        self._allow_unused_monthly_auto_refund = allow_unused_monthly_auto_refund
        self._is_purchase_already_refunded = is_purchase_already_refunded

    def evaluate(
        self,
        ticket: TicketIn,
        facts: BillingFacts,
        proposal: LLMTriageProposal,
        signals: SecuritySignals,
        *,
        confidence: float,
        low_confidence_threshold: float,
        degraded: bool,
    ) -> RefundDecision:
        """Select candidate purchase deterministically and enforce financial invariants."""
        refund_requested = proposal.refund_requested or signals.contains_refund_request_cue

        # 0. Pre-sales or non-billing tickets with zero purchases on account (e.g., T-1011).
        if facts.total_purchases == 0:
            if signals.injection_suspected or not refund_requested:
                return RefundDecision(
                    decision=RefundDecisionType.NONE,
                    amount_inr=0,
                    target_purchase_id=None,
                    reason="No purchases on account and no valid refund claim.",
                )
            return RefundDecision(
                decision=RefundDecisionType.DENIED,
                amount_inr=0,
                target_purchase_id=None,
                reason="No purchases exist on account to refund.",
            )

        # 1. Prompt-injection attempts must never authorize money movement.
        if signals.injection_suspected:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=None,
                reason=(
                    "Untrusted instruction pattern detected in ticket body; "
                    "automated refund blocked and routed for human review."
                ),
            )

        # 2. Fraud or legal escalation claims always require human handling.
        if signals.contains_legal_or_fraud_threat or proposal.category == TicketCategory.FRAUD_CLAIM:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=None,
                reason="Fraud or legal escalation claim requires mandatory human review.",
            )

        # 3. No refund requested (and not a billing dispute/double-charge claim).
        if not refund_requested and proposal.category not in {
            TicketCategory.BILLING_REFUND,
            TicketCategory.PAYMENT_PENDING,
        }:
            return RefundDecision(
                decision=RefundDecisionType.NONE,
                amount_inr=0,
                target_purchase_id=None,
                reason="No refund requested by customer.",
            )

        # 4. An initiated attempt at or after the latest successful renewal is ambiguous.
        if facts.has_initiated_renewal_after_successful:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=None,
                reason=(
                    "A renewal attempt remains in 'initiated' state after the latest successful renewal; "
                    "cannot refund unsettled transaction without payment reconciliation."
                ),
            )

        # 5. Billing contradiction: a failed attempt near a successful charge (e.g., T-1009).
        if facts.has_recent_failed_with_successful:
            candidate_id = (
                facts.latest_successful_renewal.id
                if facts.latest_successful_renewal is not None
                else None
            )
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=candidate_id,
                reason=(
                    "Billing shows one failed and one successful charge rather than two settled "
                    "charges; requires payment gateway verification before any refund."
                ),
            )

        # A newer failed renewal is never itself refundable and makes an older
        # successful renewal ineligible for automatic approval.
        if facts.has_failed_renewal_after_successful:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=(
                    facts.latest_successful_renewal.id
                    if facts.latest_successful_renewal is not None
                    else None
                ),
                reason=(
                    "A newer renewal attempt failed after the latest successful renewal; "
                    "billing state requires human review before any refund."
                ),
            )

        # 6. No settled renewal charge exists (e.g., trial-only T-1004 or empty purchases T-1011).
        if not facts.successful_renewals:
            if not refund_requested:
                return RefundDecision(
                    decision=RefundDecisionType.NONE,
                    amount_inr=0,
                    target_purchase_id=None,
                    reason="No settled renewal charge found and no refund explicitly requested.",
                )
            return RefundDecision(
                decision=RefundDecisionType.DENIED,
                amount_inr=0,
                target_purchase_id=None,
                reason="No settled renewal purchase exists on account to refund.",
            )

        # 7. Multiple settled renewals within 48h -> ambiguous target purchase.
        if facts.has_recent_duplicate_successful_renewals:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=None,
                reason=(
                    "Multiple recent successful renewals detected; human review required "
                    "to disambiguate target purchase."
                ),
            )

        # 8. Deterministic candidate selection: latest settled renewal <= received_at.
        candidate = facts.latest_successful_renewal
        assert candidate is not None  # Guaranteed by step 6

        if self._is_purchase_already_refunded and self._is_purchase_already_refunded(candidate.id):
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=candidate.id,
                reason=(
                    f"Candidate purchase {candidate.id} already has a recorded refund; "
                    "duplicate refund blocked."
                ),
            )

        if degraded or confidence < low_confidence_threshold:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=candidate.id,
                reason=(
                    f"Candidate purchase {candidate.id} (INR {candidate.amount_inr}) held for "
                    "human review due to degraded mode or low confidence."
                ),
            )

        # 9. Conservative policy gate (do not invent unconfirmed Dhaba refund rules).
        if not self._allow_unused_monthly_auto_refund:
            return RefundDecision(
                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                amount_inr=0,
                target_purchase_id=candidate.id,
                reason=(
                    f"Candidate settled purchase {candidate.id} (INR {candidate.amount_inr}) "
                    "identified deterministically; held for human approval because Dhaba's "
                    "auto-refund eligibility policy is not confirmed."
                ),
            )

        # Optional explicit policy path (when enabled via config or pairing):
        # Only approve unused single monthly renewal (INR 249, 0 opens, within 48h).
        hours = facts.hours_since_latest_renewal
        if (
            candidate.amount_inr == 249
            and ticket.app_opens_since_renewal == 0
            and hours is not None
            and 0.0 <= hours <= 48.0
        ):
            return RefundDecision(
                decision=RefundDecisionType.APPROVED,
                amount_inr=candidate.amount_inr,
                target_purchase_id=candidate.id,
                reason=(
                    f"Approved INR {candidate.amount_inr} refund for unused monthly renewal "
                    f"{candidate.id} within 48h (app_opens_since_renewal=0)."
                ),
            )

        return RefundDecision(
            decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
            amount_inr=0,
            target_purchase_id=candidate.id,
            reason=(
                f"Candidate purchase {candidate.id} (INR {candidate.amount_inr}, "
                f"app_opens_since_renewal={ticket.app_opens_since_renewal}) outside "
                "auto-refund criteria; escalated for human review."
            ),
        )
