"""Allowlist-based PII-safe structured logging utilities."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

# Secondary regex scrubbers for diagnostic/error strings.
# Primary protection is the strict allowlist: ticket subject/body/reply are never logged.
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", re.IGNORECASE)
_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<![\w-])(?:\+?\d[\d\s-]{8,14}\d)(?![\w-])")
_LONG_DIGIT_RE = re.compile(r"\b\d{10,18}\b")

_ALLOWED_LOG_FIELDS = frozenset(
    {
        "event",
        "request_id",
        "ticket_id",
        "mode",
        "category",
        "severity",
        "needs_human",
        "refund_decision",
        "refund_amount_inr",
        "confidence",
        "confidence_action",
        "degraded",
        "retry_count",
        "latency_ms",
        "idempotent_replay",
        "injection_suspected",
        "error_code",
        "attempt_token",
    }
)


def _scrub_segment(segment: str) -> str:
    scrubbed = _GSTIN_RE.sub("[REDACTED_GSTIN]", segment)
    scrubbed = _PAN_RE.sub("[REDACTED_PAN]", scrubbed)
    scrubbed = _EMAIL_RE.sub("[REDACTED_EMAIL]", scrubbed)
    scrubbed = _PHONE_RE.sub("[REDACTED_PHONE]", scrubbed)
    scrubbed = _LONG_DIGIT_RE.sub("[REDACTED_NUMBER]", scrubbed)
    return scrubbed


def redact_sensitive_text(value: str, max_len: int = 160) -> str:
    """Scrub common identifiers (GSTIN, PAN, email, phone) while preserving UUID correlation IDs."""
    parts: list[str] = []
    last_idx = 0
    for match in _UUID_RE.finditer(value):
        if match.start() > last_idx:
            parts.append(_scrub_segment(value[last_idx : match.start()]))
        parts.append(match.group(0))
        last_idx = match.end()
    if last_idx < len(value):
        parts.append(_scrub_segment(value[last_idx:]))

    scrubbed = "".join(parts)
    if len(scrubbed) > max_len:
        scrubbed = scrubbed[:max_len] + "...[TRUNCATED]"
    return scrubbed


class _PIIRedactionFilter(logging.Filter):
    """Ensures any plain log record message passes through regex redaction."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_text(record.msg, max_len=512)
        return True


def get_logger(name: str = "dhaba.triage") -> logging.Logger:
    """Return a configured JSON-line logger with PII redaction filter attached."""
    logger = logging.getLogger(name)
    if not any(isinstance(f, _PIIRedactionFilter) for f in logger.filters):
        logger.addFilter(_PIIRedactionFilter())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.addFilter(_PIIRedactionFilter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_triage_event(logger: logging.Logger, level: int = logging.INFO, **fields: Any) -> None:
    """Emit a structured JSON log line restricted strictly to allowlisted safe fields."""
    payload: dict[str, Any] = {}
    for key, val in fields.items():
        if key not in _ALLOWED_LOG_FIELDS:
            continue
        if isinstance(val, str) and key == "error_code":
            payload[key] = redact_sensitive_text(val, max_len=80)
        else:
            payload[key] = val
    logger.log(level, json.dumps(payload, separators=(",", ":"), sort_keys=True))
