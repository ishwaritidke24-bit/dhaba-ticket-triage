"""Strict Pydantic schemas and enums for Dhaba ticket triage."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr


class PurchaseType(str, Enum):
    TRIAL = "trial"
    RENEWAL = "renewal"


class PurchaseStatus(str, Enum):
    INITIATED = "initiated"
    FAILED = "failed"
    SUCCESSFUL = "successful"


class Purchase(BaseModel):
    """Single billing record attached to a support ticket."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    type: PurchaseType
    amount_inr: int = Field(ge=0)
    status: PurchaseStatus
    at: datetime


class TicketIn(BaseModel):
    """Inbound support ticket schema matching dhaba_tickets.json."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    received_at: datetime
    subject: str
    body: str
    purchases: list[Purchase] = Field(default_factory=list)
    app_opens_since_renewal: int = Field(ge=0)


class TicketCategory(str, Enum):
    """Closed set of actionable support triage categories."""

    BILLING_REFUND = "billing_refund"
    PAYMENT_PENDING = "payment_pending"
    CANCELLATION = "cancellation"
    TECHNICAL_BUG = "technical_bug"
    ACCOUNT_RECOVERY = "account_recovery"
    INVOICE_REQUEST = "invoice_request"
    FEATURE_REQUEST = "feature_request"
    PRE_SALES_QUESTION = "pre_sales_question"
    FRAUD_CLAIM = "fraud_claim"
    UNKNOWN = "unknown"


class SeverityLevel(str, Enum):
    """Documented 4-level operational severity scale."""

    LOW = "low"          # Non-urgent feedback, feature request, general inquiry
    MEDIUM = "medium"    # Routine billing/account/invoice request without immediate risk
    HIGH = "high"        # Payment failure, app crash, active charge dispute, urgent cancel
    CRITICAL = "critical"  # Fraud allegation, regulatory/legal threat, or severe escalation


class UserLanguage(str, Enum):
    EN = "en"
    HINGLISH = "hinglish"
    OTHER = "other"


class RefundDecisionType(str, Enum):
    NONE = "none"
    DENIED = "denied"
    PENDING_HUMAN_REVIEW = "pending_human_review"
    APPROVED = "approved"


class RefundDecision(BaseModel):
    """Financial output owned exclusively by the deterministic policy engine."""

    model_config = ConfigDict(extra="forbid")

    decision: RefundDecisionType
    amount_inr: int = Field(ge=0)
    target_purchase_id: str | None = None
    reason: str = Field(min_length=1)


class LLMTriageProposal(BaseModel):
    """Untrusted model output schema. Contains NO refund approval or amount fields."""

    model_config = ConfigDict(extra="forbid")

    category: TicketCategory
    severity: SeverityLevel
    user_language: UserLanguage
    refund_requested: StrictBool
    reply_draft: Annotated[StrictStr, Field(min_length=1, max_length=2000)]
    model_confidence: Annotated[StrictFloat | StrictInt, Field(ge=0.0, le=1.0)]
    ambiguity_notes: Annotated[StrictStr, Field(max_length=500)] = ""


class TriageResponse(BaseModel):
    """Public response returned by POST /triage."""

    model_config = ConfigDict(extra="forbid")

    ticket_id: str
    category: TicketCategory
    severity: SeverityLevel
    refund: RefundDecision
    reply_draft: str
    needs_human: bool
    confidence: float = Field(ge=0.0, le=1.0)
    confidence_action: str
    degraded: bool = False
    idempotent_replay: bool = False
