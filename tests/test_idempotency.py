"""Tests for sequential idempotency, concurrent duplicate races, payload conflicts, and fencing."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.schemas import (
    RefundDecision,
    RefundDecisionType,
    SeverityLevel,
    TicketCategory,
    TriageResponse,
)
from app.storage.repository import ClaimStatus, StaleFenceError, TriageRepository, compute_payload_hash


def _ticket_1001() -> dict:
    data = json.loads(Path("dhaba_tickets.json").read_text(encoding="utf-8"))
    return data["tickets"][0]


def test_sequential_duplicate_ticket_id_is_idempotent(tmp_path: Path) -> None:
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "idem1.db"),
        allow_unused_monthly_auto_refund=True,
    )
    app = create_app(settings)
    client = TestClient(app)
    ticket = _ticket_1001()

    r1 = client.post("/triage", json=ticket)
    r2 = client.post("/triage", json=ticket)
    assert r1.status_code == 200
    assert r2.status_code == 200
    b1, b2 = r1.json(), r2.json()
    assert b1["idempotent_replay"] is False
    assert b2["idempotent_replay"] is True
    assert b1["refund"] == b2["refund"]
    assert app.state.triage_service.repository.count_refunds() == 1


def test_same_ticket_id_with_modified_payload_returns_409(tmp_path: Path) -> None:
    settings = Settings(triage_mode="replay", db_path=str(tmp_path / "idem2.db"))
    client = TestClient(create_app(settings))
    ticket = _ticket_1001()
    assert client.post("/triage", json=ticket).status_code == 200

    modified = dict(ticket)
    modified["body"] = "different body for same ticket id"
    resp = client.post("/triage", json=modified)
    assert resp.status_code == 409


def test_concurrent_duplicate_requests_never_double_refund(tmp_path: Path) -> None:
    settings = Settings(
        triage_mode="replay",
        db_path=str(tmp_path / "idem_conc.db"),
        allow_unused_monthly_auto_refund=True,
    )
    app = create_app(settings)
    client = TestClient(app)
    ticket = _ticket_1001()

    def _submit(_: int) -> int:
        return client.post("/triage", json=ticket).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(_submit, range(8)))

    assert all(code in {200, 409} for code in statuses)
    assert 200 in statuses
    assert app.state.triage_service.repository.count_refunds() == 1


def test_stale_lease_fencing_blocks_zombie_worker(tmp_path: Path) -> None:
    repo = TriageRepository(str(tmp_path / "fence.db"), lease_ttl_seconds=30)
    ticket = _ticket_1001()
    payload_hash = compute_payload_hash(ticket)

    # Worker A claims attempt_token=1
    c1 = repo.claim_ticket("T-1001", payload_hash)
    assert c1.status == ClaimStatus.ACQUIRED
    assert c1.attempt_token == 1

    # Simulate lease expiration in DB so Worker B reclaims attempt_token=2
    expired = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    with closing(repo._connect()) as conn:
        conn.execute(
            "UPDATE triage_records SET lease_expires_at = ? WHERE ticket_id = ?;",
            (expired, "T-1001"),
        )

    c2 = repo.claim_ticket("T-1001", payload_hash)
    assert c2.status == ClaimStatus.ACQUIRED
    assert c2.attempt_token == 2

    dummy_response = TriageResponse(
        ticket_id="T-1001",
        category=TicketCategory.BILLING_REFUND,
        severity=SeverityLevel.HIGH,
        refund=RefundDecision(
            decision=RefundDecisionType.APPROVED,
            amount_inr=249,
            target_purchase_id="pay_A2",
            reason="Approved",
        ),
        reply_draft="Refund approved.",
        needs_human=False,
        confidence=0.90,
        confidence_action="normal_confidence",
    )

    # Zombie Worker A (attempt_token=1) MUST be rejected and NOT write refund_ledger
    with pytest.raises(StaleFenceError):
        repo.complete_ticket("T-1001", 1, dummy_response)
    assert repo.count_refunds() == 0

    # Active Worker B (attempt_token=2) commits cleanly
    repo.complete_ticket("T-1001", 2, dummy_response)
    assert repo.count_refunds() == 1
