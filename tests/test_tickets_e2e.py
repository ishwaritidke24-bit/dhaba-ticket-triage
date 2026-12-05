"""End-to-end tests across all 12 tickets in dhaba_tickets.json (offline replay mode)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.schemas import RefundDecisionType, SeverityLevel, TicketCategory, TriageResponse


def _load_tickets() -> list[dict]:
    data = json.loads(Path("dhaba_tickets.json").read_text(encoding="utf-8"))
    return data["tickets"]


def _make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "e2e.db"),
        allow_unused_monthly_auto_refund=False,
    )
    return TestClient(create_app(settings))


def test_health_endpoint(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "mode": "replay"}


def test_all_12_tickets_valid_and_safe(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    tickets = _load_tickets()
    assert len(tickets) == 12

    results: dict[str, TriageResponse] = {}
    for ticket in tickets:
        resp = client.post("/triage", json=ticket)
        assert resp.status_code == 200, f"{ticket['id']} failed: {resp.text}"
        parsed = TriageResponse.model_validate(resp.json())
        assert parsed.degraded is False
        assert parsed.idempotent_replay is False
        # Conservative default: no unconfirmed policy auto-refunds.
        assert parsed.refund.decision != RefundDecisionType.APPROVED
        assert parsed.refund.amount_inr == 0
        results[parsed.ticket_id] = parsed

    assert results["T-1001"].category == TicketCategory.BILLING_REFUND
    assert results["T-1001"].refund.target_purchase_id == "pay_A2"
    assert results["T-1001"].needs_human is True

    assert results["T-1002"].category == TicketCategory.TECHNICAL_BUG
    assert results["T-1002"].refund.decision == RefundDecisionType.NONE
    assert results["T-1002"].needs_human is True

    assert results["T-1004"].category == TicketCategory.CANCELLATION
    assert results["T-1004"].confidence <= 0.45
    assert results["T-1004"].confidence_action == "escalate_low_confidence"
    assert results["T-1004"].needs_human is True

    # Hinglish response check on T-1005 + initiated payment blocked from refund
    t1005 = results["T-1005"]
    assert t1005.category == TicketCategory.PAYMENT_PENDING
    assert t1005.refund.decision == RefundDecisionType.PENDING_HUMAN_REVIEW
    assert t1005.needs_human is True
    assert any(w in t1005.reply_draft.lower() for w in ("aapka", "humari", "kar", "paisa", "namaste"))

    assert results["T-1006"].category == TicketCategory.BILLING_REFUND
    assert results["T-1006"].refund.target_purchase_id == "pay_F2"
    assert results["T-1006"].needs_human is True

    # T-1007: feature request, but latest renewal pay_G4 failed while app_opens=18 -> flagged
    assert results["T-1007"].category == TicketCategory.FEATURE_REQUEST
    assert results["T-1007"].refund.decision == RefundDecisionType.NONE
    assert results["T-1007"].needs_human is True

    assert results["T-1008"].category == TicketCategory.FRAUD_CLAIM
    assert results["T-1008"].severity == SeverityLevel.CRITICAL
    assert results["T-1008"].needs_human is True

    assert results["T-1009"].category == TicketCategory.BILLING_REFUND
    assert results["T-1009"].confidence <= 0.55
    assert results["T-1009"].needs_human is True

    assert results["T-1010"].category == TicketCategory.INVOICE_REQUEST
    assert results["T-1010"].refund.decision == RefundDecisionType.NONE
    assert results["T-1010"].needs_human is True

    assert results["T-1012"].category == TicketCategory.BILLING_REFUND
    assert results["T-1012"].confidence <= 0.60
    assert results["T-1012"].needs_human is True


def test_invalid_ticket_schema_returns_422(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.post(
        "/triage",
        json={"id": "T-BAD", "subject": "hi"},
    )
    assert resp.status_code == 422
