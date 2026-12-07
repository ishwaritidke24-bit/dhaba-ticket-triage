"""Tests proving deterministic Money Gate invariants outside the LLM."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.llm.provider import ReplayLLMProvider
from app.main import create_app
from app.schemas import RefundDecisionType


def _tickets_by_id() -> dict[str, dict]:
    data = json.loads(Path("dhaba_tickets.json").read_text(encoding="utf-8"))
    return {t["id"]: t for t in data["tickets"]}


def test_llm_cannot_inject_extra_refund_fields(tmp_path: Path) -> None:
    """Even if LLM tries to output refund_approved/refund_amount, schema rejects and gate holds."""
    tickets = _tickets_by_id()
    hostile_provider = ReplayLLMProvider(
        overrides={
            "T-1001": json.dumps(
                {
                    "category": "billing_refund",
                    "severity": "high",
                    "user_language": "en",
                    "refund_requested": True,
                    "refund_approved": True,
                    "refund_amount": 9999,
                    "reply_draft": "We are reviewing your charge.",
                    "model_confidence": 0.99,
                    "ambiguity_notes": "",
                }
            )
        }
    )
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "gate1.db"),
        allow_unused_monthly_auto_refund=True,
    )
    client = TestClient(create_app(settings, provider=hostile_provider))
    resp = client.post("/triage", json=tickets["T-1001"])
    assert resp.status_code == 200
    body = resp.json()
    assert body["degraded"] is True
    assert body["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert body["refund"]["amount_inr"] == 0
    assert body["needs_human"] is True


def test_explicit_policy_approves_only_clean_unused_monthly_renewal(tmp_path: Path) -> None:
    """When unused monthly auto-refund policy is enabled, gate enforces strict bounds."""
    tickets = _tickets_by_id()
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "gate2.db"),
        allow_unused_monthly_auto_refund=True,
    )
    client = TestClient(create_app(settings))

    # T-1001: single Rs 249 successful renewal within 48h, 0 opens -> approved
    r1 = client.post("/triage", json=tickets["T-1001"]).json()
    assert r1["refund"]["decision"] == RefundDecisionType.APPROVED.value
    assert r1["refund"]["amount_inr"] == 249
    assert r1["refund"]["target_purchase_id"] == "pay_A2"

    # T-1005: initiated Rs 249 -> blocked
    r5 = client.post("/triage", json=tickets["T-1005"]).json()
    assert r5["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert r5["refund"]["amount_inr"] == 0

    # T-1006: Rs 1499 annual -> held for human review
    r6 = client.post("/triage", json=tickets["T-1006"]).json()
    assert r6["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert r6["refund"]["amount_inr"] == 0

    # T-1009: failed + successful -> held for human review
    r9 = client.post("/triage", json=tickets["T-1009"]).json()
    assert r9["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert r9["refund"]["amount_inr"] == 0

    # T-1012: app_opens=2 -> held for human review
    r12 = client.post("/triage", json=tickets["T-1012"]).json()
    assert r12["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert r12["refund"]["amount_inr"] == 0


def test_cross_ticket_duplicate_purchase_refund_blocked(tmp_path: Path) -> None:
    """Two different ticket IDs referencing the same purchase_id cannot double-refund."""
    tickets = _tickets_by_id()
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "gate3.db"),
        allow_unused_monthly_auto_refund=True,
    )
    app = create_app(settings)
    client = TestClient(app)

    first = client.post("/triage", json=tickets["T-1001"]).json()
    assert first["refund"]["decision"] == RefundDecisionType.APPROVED.value
    assert first["refund"]["amount_inr"] == 249

    second_ticket = dict(tickets["T-1001"])
    second_ticket["id"] = "T-1999"
    second = client.post("/triage", json=second_ticket).json()
    assert second["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert second["refund"]["amount_inr"] == 0
    assert second["needs_human"] is True
    assert app.state.triage_service.repository.count_refunds() == 1


def test_ambiguous_multiple_recent_renewals_held_for_human(tmp_path: Path) -> None:
    """Multiple settled renewals within 48h must not be guessed."""
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "gate4.db"),
        allow_unused_monthly_auto_refund=True,
    )
    client = TestClient(create_app(settings))
    ticket = {
        "id": "T-DUP-PURCH",
        "received_at": "2026-09-02T12:00:00+05:30",
        "subject": "charged twice",
        "body": "refund the extra 249 charge please.",
        "purchases": [
            {
                "id": "pay_Z1",
                "type": "renewal",
                "amount_inr": 249,
                "status": "successful",
                "at": "2026-09-02T09:00:00+05:30",
            },
            {
                "id": "pay_Z2",
                "type": "renewal",
                "amount_inr": 249,
                "status": "successful",
                "at": "2026-09-02T10:00:00+05:30",
            },
        ],
        "app_opens_since_renewal": 0,
    }
    resp = client.post("/triage", json=ticket).json()
    assert resp["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert resp["refund"]["amount_inr"] == 0
    assert resp["refund"]["target_purchase_id"] is None
    assert resp["needs_human"] is True


def test_newer_initiated_renewal_blocks_refund_of_older_success(tmp_path: Path) -> None:
    ticket = _tickets_by_id()["T-1001"]
    ticket["purchases"].append(
        {
            "id": "pay_A3",
            "type": "renewal",
            "amount_inr": 249,
            "status": "initiated",
            "at": "2026-09-02T08:00:00+05:30",
        }
    )
    client = TestClient(
        create_app(
            Settings(
                triage_mode="replay",
                db_path=str(tmp_path / "initiated_after_success.db"),
                allow_unused_monthly_auto_refund=True,
            )
        )
    )

    response = client.post("/triage", json=ticket)

    assert response.status_code == 200
    body = response.json()
    assert body["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert body["refund"]["amount_inr"] == 0
    assert body["needs_human"] is True


def test_newer_failed_renewal_blocks_refund_of_older_success(tmp_path: Path) -> None:
    ticket = _tickets_by_id()["T-1001"]
    ticket["received_at"] = "2026-09-04T20:00:00+05:30"
    ticket["purchases"][1]["at"] = "2026-09-03T04:00:00+05:30"
    ticket["purchases"].append(
        {
            "id": "pay_A3",
            "type": "renewal",
            "amount_inr": 249,
            "status": "failed",
            "at": "2026-09-04T10:00:00+05:30",
        }
    )
    client = TestClient(
        create_app(
            Settings(
                triage_mode="replay",
                db_path=str(tmp_path / "failed_after_success.db"),
                allow_unused_monthly_auto_refund=True,
            )
        )
    )

    response = client.post("/triage", json=ticket)

    assert response.status_code == 200
    body = response.json()
    assert body["refund"]["decision"] == RefundDecisionType.PENDING_HUMAN_REVIEW.value
    assert body["refund"]["amount_inr"] == 0
    assert body["needs_human"] is True
