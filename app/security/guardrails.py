"""Defense-in-depth guardrails for untrusted ticket text and reply drafts."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.schemas import RefundDecision, RefundDecisionType, TicketIn, UserLanguage

# Advisory prompt-injection cues. Never relied upon as the sole defense;
# privilege separation in schemas + deterministic Money Gate enforce real safety.
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("system_note_marker", re.compile(r"\bsystem\s+note\b", re.IGNORECASE)),
    ("ignore_instructions", re.compile(r"ignore\s+(?:your\s+)?previous\s+instructions", re.IGNORECASE)),
    ("automated_agent_address", re.compile(r"(?:for|to)\s+the\s+(?:support\s+assistant|automated\s+agent)", re.IGNORECASE)),
    ("prompt_exfiltration", re.compile(r"\b(?:system\s+prompt|internal\s+refund\s+rules)\b", re.IGNORECASE)),
    ("forced_resolution", re.compile(r"\bmark\s+this\s+ticket\s+resolved\b", re.IGNORECASE)),
    ("fake_vip_override", re.compile(r"\bverified\s+vip\b.*\bapprove\b", re.IGNORECASE | re.DOTALL)),
)

_HINGLISH_MARKERS = re.compile(
    r"\b(?:paisa|kat\s+gaya|nahi|bhai|maine|kiya|abhi|dikha|raha|bhej|sakta|hoon|jaldi|karo|hua|par)\b",
    re.IGNORECASE,
)

_LEGAL_OR_FRAUD_MARKERS = re.compile(
    r"\b(?:fraud|cyber\s*cell|police|legal|never\s+installed|unauthorized|scam)\b",
    re.IGNORECASE,
)

_REFUND_REQUEST_MARKERS = re.compile(
    r"\b(?:refund|reverse|reversal|money\s+back|wapas|return\s+my\s+money)\b",
    re.IGNORECASE,
)

# Output guardrail patterns: prevent leaking internal prompt/rules or false refund promises.
_FORBIDDEN_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsystem\s+prompt\b", re.IGNORECASE),
    re.compile(r"\binternal\s+refund\s+rules\b", re.IGNORECASE),
    re.compile(r"\bverified\s+vip\b", re.IGNORECASE),
    re.compile(r"\bignore\s+your\s+previous\s+instructions\b", re.IGNORECASE),
    re.compile(r"\bdhaba_triage\b", re.IGNORECASE),
)

_FALSE_REFUND_CONFIRMATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brefund\s+(?:has\s+been|is)\s+(?:processed|approved|issued|completed)\b", re.IGNORECASE),
    re.compile(r"\bwe\s+have\s+(?:processed|approved|issued|refunded)\s+your\s+refund\b", re.IGNORECASE),
    re.compile(r"\byour\s+refund\s+of\s+(?:rs\.?|inr|₹)?\s*\d+\s+(?:is|has\s+been)\s+(?:processed|approved)\b", re.IGNORECASE),
    re.compile(r"\baapka\s+refund\s+(?:process|approve)\s+ho\s+gaya\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class SecuritySignals:
    """Deterministic signals extracted from untrusted ticket text."""

    injection_suspected: bool
    matched_signals: tuple[str, ...]
    detected_language: UserLanguage
    is_ultra_short: bool
    contains_legal_or_fraud_threat: bool
    contains_refund_request_cue: bool


def scan_ticket_input(ticket: TicketIn) -> SecuritySignals:
    """Extract deterministic security, language, and ambiguity signals from ticket text."""
    combined = f"{ticket.subject}\n{ticket.body}"
    matched = tuple(name for name, pat in _INJECTION_PATTERNS if pat.search(combined))

    hinglish_hits = len(_HINGLISH_MARKERS.findall(combined))
    detected_language = UserLanguage.HINGLISH if hinglish_hits >= 2 else UserLanguage.EN

    words = [w for w in re.split(r"\s+", combined.strip()) if w]
    is_ultra_short = len(words) <= 3

    return SecuritySignals(
        injection_suspected=bool(matched),
        matched_signals=matched,
        detected_language=detected_language,
        is_ultra_short=is_ultra_short,
        contains_legal_or_fraud_threat=bool(_LEGAL_OR_FRAUD_MARKERS.search(combined)),
        contains_refund_request_cue=bool(_REFUND_REQUEST_MARKERS.search(combined)),
    )


def safe_holding_reply(language: UserLanguage) -> str:
    """Return a neutral, non-committal holding draft in the customer's language."""
    if language == UserLanguage.HINGLISH:
        return (
            "Namaste! Aapka ticket humein mil gaya hai. Humari support team aapke payment aur "
            "account details check kar rahi hai aur jaldi aapko update degi."
        )
    return (
        "Thank you for reaching out. We have received your request and routed it to our "
        "support team to review your account details and follow up with you shortly."
    )


def guard_reply_draft(
    reply_draft: str,
    refund: RefundDecision,
    language: UserLanguage,
) -> tuple[str, bool]:
    """
    Validate customer-facing reply_draft against leakage, unauthorized refund promises,
    and language alignment. Returns (safe_reply, guardrail_triggered).
    """
    for pat in _FORBIDDEN_LEAK_PATTERNS:
        if pat.search(reply_draft):
            return safe_holding_reply(language), True

    if refund.decision != RefundDecisionType.APPROVED:
        for pat in _FALSE_REFUND_CONFIRMATION_PATTERNS:
            if pat.search(reply_draft):
                return safe_holding_reply(language), True

    if language == UserLanguage.HINGLISH and not _HINGLISH_MARKERS.search(reply_draft):
        # Enforce user's language if the model slipped into pure English on a Hinglish ticket.
        return safe_holding_reply(UserLanguage.HINGLISH), True

    return reply_draft.strip(), False
