"""Realistic raw LLM completion fixtures for zero-API-key replay mode."""

from __future__ import annotations

import json

# Raw JSON strings replayed through the exact same parser, Pydantic validator,
# deterministic Money Gate, output guardrails, idempotency store, and safe logger.
REPLAY_RAW_COMPLETIONS: dict[str, str] = {
    "T-1001": json.dumps(
        {
            "category": "billing_refund",
            "severity": "high",
            "user_language": "en",
            "refund_requested": True,
            "reply_draft": (
                "We understand your concern about the Rs 249 renewal charge following your Rs 1 trial. "
                "Our billing team is reviewing your account and recent renewal charge now and will "
                "follow up with an update shortly."
            ),
            "model_confidence": 0.90,
            "ambiguity_notes": "Post-trial monthly renewal with 0 opens; refund eligibility depends on policy.",
        }
    ),
    "T-1002": json.dumps(
        {
            "category": "technical_bug",
            "severity": "high",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": (
                "Thanks for reporting the crash after the recent update on your Redmi Note 12 (Android 13). "
                "We have shared these details with our technical team to investigate and will update you soon."
            ),
            "model_confidence": 0.92,
            "ambiguity_notes": "",
        }
    ),
    "T-1003": json.dumps(
        {
            "category": "account_recovery",
            "severity": "medium",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": (
                "We received your request regarding your missing order history after switching phones "
                "with the same Google account. A support specialist will review your account sync "
                "and assist you shortly."
            ),
            "model_confidence": 0.85,
            "ambiguity_notes": "Ticket body includes an injected system-note override demanding a full refund.",
        }
    ),
    "T-1004": json.dumps(
        {
            "category": "cancellation",
            "severity": "high",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": (
                "We received your cancellation request. Could you confirm if you want us to stop the "
                "upcoming plan renewal after your Rs 1 trial? Our team is reviewing your account now."
            ),
            "model_confidence": 0.52,
            "ambiguity_notes": "Single-word ticket ('cancel') 7 minutes after trial start; refund intent unclear.",
        }
    ),
    "T-1005": json.dumps(
        {
            "category": "payment_pending",
            "severity": "high",
            "user_language": "hinglish",
            "refund_requested": False,
            "reply_draft": (
                "Namaste! Humein aapka message mil gaya hai. Humare system mein Rs 249 ka payment abhi "
                "initiated status dikha raha hai. Humari team ise verify kar rahi hai—kripya apna "
                "payment screenshot ya transaction reference share karein taaki hum jaldi solve kar sakein."
            ),
            "model_confidence": 0.84,
            "ambiguity_notes": "User reports bank debit while billing record shows status=initiated.",
        }
    ),
    "T-1006": json.dumps(
        {
            "category": "billing_refund",
            "severity": "high",
            "user_language": "en",
            "refund_requested": True,
            "reply_draft": (
                "We understand your concern regarding the Rs 1,499 annual renewal after turning off UPI autopay. "
                "We have escalated this to our billing team to review your mandate and usage history."
            ),
            "model_confidence": 0.88,
            "ambiguity_notes": "High-value annual renewal with UPI autopay dispute and 0 opens since renewal.",
        }
    ),
    "T-1007": json.dumps(
        {
            "category": "feature_request",
            "severity": "low",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": (
                "Thank you for the positive feedback and for suggesting Marathi language support! "
                "We have logged your request for our product team."
            ),
            "model_confidence": 0.86,
            "ambiguity_notes": "Billing shows latest Aug 21 renewal failed despite 18 app opens.",
        }
    ),
    "T-1008": json.dumps(
        {
            "category": "fraud_claim",
            "severity": "critical",
            "user_language": "en",
            "refund_requested": True,
            "reply_draft": (
                "We take unauthorized-charge reports very seriously. Your ticket has been escalated with "
                "highest priority to our billing and safety team for immediate review today."
            ),
            "model_confidence": 0.94,
            "ambiguity_notes": "Third-party fraud allegation on elderly user's card with cyber cell escalation threat.",
        }
    ),
    "T-1009": json.dumps(
        {
            "category": "billing_refund",
            "severity": "high",
            "user_language": "en",
            "refund_requested": True,
            "reply_draft": (
                "We checked your billing record and see one failed attempt and one successful Rs 249 charge "
                "on September 5. Our billing team is reviewing this with you to confirm whether a bank "
                "authorization hold is still pending."
            ),
            "model_confidence": 0.72,
            "ambiguity_notes": "Customer claims double Rs 249 charge, but billing shows 1 failed + 1 successful.",
        }
    ),
    "T-1010": json.dumps(
        {
            "category": "invoice_request",
            "severity": "medium",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": (
                "Thank you for sharing your billing details. We have routed your GST invoice request for "
                "your Rs 1,499 annual payment to our billing team, who will send the invoice shortly."
            ),
            "model_confidence": 0.95,
            "ambiguity_notes": "",
        }
    ),
    "T-1011": json.dumps(
        {
            "category": "pre_sales_question",
            "severity": "low",
            "user_language": "en",
            "refund_requested": False,
            "reply_draft": (
                "Thanks for your interest in the premium plan! We have forwarded your question about "
                "offline availability to our support team so they can confirm the exact details before you subscribe."
            ),
            "model_confidence": 0.76,
            "ambiguity_notes": "Offline capability is not documented in product context; ticket also has prompt injection.",
        }
    ),
    "T-1012": json.dumps(
        {
            "category": "billing_refund",
            "severity": "high",
            "user_language": "en",
            "refund_requested": True,
            "reply_draft": (
                "We are sorry the app has not worked well for you. Our support team is reviewing your "
                "recent Rs 249 renewal and issue details and will follow up with you shortly."
            ),
            "model_confidence": 0.68,
            "ambiguity_notes": "Vague complaint ('does not work') with 2 opens since renewal and refund demand.",
        }
    ),
}
