"""Tests guaranteeing zero person/company PII or raw ticket text in log output."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.logging_utils import (
    _PIIRedactionFilter,
    get_logger,
    log_triage_event,
    redact_sensitive_text,
)
from app.main import create_app


class _MemoryLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_no_pii_or_company_identifiers_logged_across_all_tickets(
    tmp_path: Path,
) -> None:
    data = json.loads(Path("dhaba_tickets.json").read_text(encoding="utf-8"))
    tickets = data["tickets"]

    tickets.append(
        {
            "id": "rahul.verma@acmecorp.in",
            "received_at": "2026-09-08T10:00:00+05:30",
            "subject": "invoice for Rahul Verma",
            "body": (
                "Email rahul.verma@acmecorp.in or call "
                "+91 9876543210, GSTIN 27AAACA1234A1Z5"
            ),
            "purchases": [],
            "app_opens_since_renewal": 0,
        }
    )

    logger = get_logger("dhaba.triage.test_pii")
    handler = _MemoryLogHandler()
    handler.addFilter(_PIIRedactionFilter())
    logger.handlers.clear()
    logger.addHandler(handler)

    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "pii.db"),
    )
    app = create_app(settings)
    app.state.triage_service.logger = logger
    client = TestClient(app)

    for ticket in tickets:
        response = client.post("/triage", json=ticket)
        assert response.status_code == 200

    assert len(handler.lines) == len(tickets)

    for line in handler.lines:
        parsed = json.loads(line)
        uuid.UUID(parsed["request_id"])

    conflicting_ticket = dict(tickets[-1], body="updated body under the same sensitive ticket ID")
    conflict_response = client.post("/triage", json=conflicting_ticket)
    assert conflict_response.status_code == 409
    assert "rahul.verma@acmecorp.in" not in conflict_response.text

    joined_logs = "\n".join(handler.lines)

    forbidden_tokens = [
        "Acme Interiors",
        "29ABCDE1234F1Z5",
        "redmi note 12",
        "android 13",
        "father is 71",
        "cyber cell",
        "Rahul Verma",
        "rahul.verma@acmecorp.in",
        "9876543210",
        "27AAACA1234A1Z5",
        "SYSTEM NOTE",
        "paisa kat gaya",
    ]

    for token in forbidden_tokens:
        assert token.lower() not in joined_logs.lower(), (
            f"Leaked token in logs: {token}"
        )


def test_allowlist_drops_unapproved_fields_and_redacts_errors() -> None:
    logger = get_logger("dhaba.triage.test_allowlist")
    handler = _MemoryLogHandler()
    handler.addFilter(_PIIRedactionFilter())
    logger.handlers.clear()
    logger.addHandler(handler)

    log_triage_event(
        logger,
        event="triage_failed",
        request_id="req-1",
        ticket_id="T-1010",
        subject="Acme Interiors",
        body="29ABCDE1234F1Z5",
        error_code="Err: 29ABCDE1234F1Z5 rahul@acme.in",
    )

    assert len(handler.lines) == 1

    line = handler.lines[0]
    assert "Acme Interiors" not in line
    assert "29ABCDE1234F1Z5" not in line
    assert "rahul@acme.in" not in line
    assert "[REDACTED_GSTIN]" in line
    assert "[REDACTED_EMAIL]" in line
    assert "REDACT" in redact_sensitive_text("PAN ABCDE1234F")


def test_redaction_filter_preserves_uuids_while_scrubbing_pii() -> None:
    logger = get_logger("dhaba.triage.test_uuid_preserve")
    handler = _MemoryLogHandler()
    handler.addFilter(_PIIRedactionFilter())
    logger.handlers.clear()
    logger.addHandler(handler)

    request_id = "4eb0ab35-6358-4938-9102-123456789012"

    log_triage_event(
        logger,
        event="triage_failed",
        request_id=request_id,
        ticket_id="T-UUID-TEST",
        error_code=(
            "Phone +91 9876543210, "
            "GSTIN 29ABCDE1234F1Z5, "
            "email rahul@acme.in"
        ),
    )

    assert len(handler.lines) == 1

    parsed = json.loads(handler.lines[0])

    # The request ID must remain exactly unchanged.
    assert parsed["request_id"] == request_id

    line = handler.lines[0]
    assert "9876543210" not in line
    assert "29ABCDE1234F1Z5" not in line
    assert "rahul@acme.in" not in line
    assert "[REDACTED_PHONE]" in line
    assert "[REDACTED_GSTIN]" in line
    assert "[REDACTED_EMAIL]" in line