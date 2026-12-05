"""Atomic SQLite repository for ticket idempotency, fencing, and refund ledger."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

from app.schemas import RefundDecision, RefundDecisionType, TriageResponse


class ClaimStatus(str, Enum):
    ACQUIRED = "acquired"
    ALREADY_COMPLETED = "already_completed"
    IN_FLIGHT = "in_flight"
    PAYLOAD_CONFLICT = "payload_conflict"


@dataclass(frozen=True)
class ClaimResult:
    status: ClaimStatus
    attempt_token: int | None = None
    stored_response: TriageResponse | None = None


class StaleFenceError(RuntimeError):
    """Raised when a worker loses its fencing token before completing persistence."""


def compute_payload_hash(ticket_dict: dict) -> str:
    """Compute a deterministic SHA-256 digest of the canonical ticket payload."""
    canonical = json.dumps(ticket_dict, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class TriageRepository:
    """SQLite-backed atomic store using WAL mode and fencing tokens."""

    def __init__(self, db_path: str, lease_ttl_seconds: int = 35) -> None:
        self._db_path = db_path
        self._lease_ttl_seconds = lease_ttl_seconds
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS triage_records (
                    ticket_id TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('processing', 'completed', 'failed')),
                    attempt_token INTEGER NOT NULL DEFAULT 1,
                    claimed_at TEXT NOT NULL,
                    lease_expires_at TEXT NOT NULL,
                    completed_at TEXT,
                    category TEXT,
                    severity TEXT,
                    needs_human INTEGER,
                    confidence REAL,
                    degraded INTEGER,
                    response_json TEXT
                );

                CREATE TABLE IF NOT EXISTS refund_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id TEXT NOT NULL UNIQUE REFERENCES triage_records(ticket_id),
                    purchase_id TEXT NOT NULL UNIQUE,
                    decision TEXT NOT NULL CHECK(decision = 'approved'),
                    amount_inr INTEGER NOT NULL CHECK(amount_inr > 0),
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _utc_now() -> datetime:
        return datetime.now(timezone.utc)

    def claim_ticket(self, ticket_id: str, payload_hash: str) -> ClaimResult:
        """Atomically claim a ticket for processing or return existing idempotent state."""
        now = self._utc_now()
        now_iso = now.isoformat()
        expires_iso = (now + timedelta(seconds=self._lease_ttl_seconds)).isoformat()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                INSERT INTO triage_records (
                    ticket_id, payload_hash, status, attempt_token, claimed_at, lease_expires_at
                )
                VALUES (?, ?, 'processing', 1, ?, ?)
                ON CONFLICT(ticket_id) DO NOTHING;
                """,
                (ticket_id, payload_hash, now_iso, expires_iso),
            )
            if cur.rowcount == 1:
                conn.execute("COMMIT;")
                return ClaimResult(status=ClaimStatus.ACQUIRED, attempt_token=1)

            row = conn.execute(
                """
                SELECT payload_hash, status, attempt_token, lease_expires_at, response_json
                FROM triage_records
                WHERE ticket_id = ?;
                """,
                (ticket_id,),
            ).fetchone()

            if row is None:
                conn.execute("ROLLBACK;")
                raise RuntimeError("Invariant failure: conflicted ticket row missing")

            if row["payload_hash"] != payload_hash:
                conn.execute("COMMIT;")
                return ClaimResult(status=ClaimStatus.PAYLOAD_CONFLICT)

            if row["status"] == "completed" and row["response_json"]:
                stored = TriageResponse.model_validate_json(row["response_json"])
                stored = stored.model_copy(update={"idempotent_replay": True})
                conn.execute("COMMIT;")
                return ClaimResult(status=ClaimStatus.ALREADY_COMPLETED, stored_response=stored)

            is_stale = row["status"] == "processing" and row["lease_expires_at"] <= now_iso
            if row["status"] == "failed" or is_stale:
                new_token = int(row["attempt_token"]) + 1
                reclaim = conn.execute(
                    """
                    UPDATE triage_records
                    SET status = 'processing',
                        attempt_token = ?,
                        claimed_at = ?,
                        lease_expires_at = ?
                    WHERE ticket_id = ?
                      AND attempt_token = ?
                      AND status = ?;
                    """,
                    (
                        new_token,
                        now_iso,
                        expires_iso,
                        ticket_id,
                        int(row["attempt_token"]),
                        row["status"],
                    ),
                )
                if reclaim.rowcount == 1:
                    conn.execute("COMMIT;")
                    return ClaimResult(status=ClaimStatus.ACQUIRED, attempt_token=new_token)

            conn.execute("COMMIT;")
            return ClaimResult(status=ClaimStatus.IN_FLIGHT)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def is_purchase_refunded(self, purchase_id: str) -> bool:
        """Check whether a purchase_id already has a committed refund in the ledger."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM refund_ledger WHERE purchase_id = ?;",
                (purchase_id,),
            ).fetchone()
            return row is not None

    def complete_ticket(
        self,
        ticket_id: str,
        attempt_token: int,
        response: TriageResponse,
    ) -> TriageResponse:
        """
        Atomically finalize triage_records and (if approved) insert into refund_ledger,
        enforcing both the attempt_token fence and purchase_id uniqueness.
        """
        now_iso = self._utc_now().isoformat()
        final_response = response

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")

            # Verify fence BEFORE recording any financial disbursement.
            lock_row = conn.execute(
                """
                SELECT status, attempt_token
                FROM triage_records
                WHERE ticket_id = ?;
                """,
                (ticket_id,),
            ).fetchone()
            if (
                lock_row is None
                or lock_row["status"] != "processing"
                or int(lock_row["attempt_token"]) != attempt_token
            ):
                conn.execute("ROLLBACK;")
                raise StaleFenceError(f"Lost fencing token for ticket {ticket_id}")

            if final_response.refund.decision == RefundDecisionType.APPROVED:
                purchase_id = final_response.refund.target_purchase_id
                amount_inr = final_response.refund.amount_inr
                if not purchase_id or amount_inr <= 0:
                    raise ValueError(
                        "Approved refund invariant violated: requires non-null purchase_id and amount > 0"
                    )
                try:
                    conn.execute(
                        """
                        INSERT INTO refund_ledger (
                            ticket_id, purchase_id, decision, amount_inr, reason, created_at
                        )
                        VALUES (?, ?, 'approved', ?, ?, ?);
                        """,
                        (
                            ticket_id,
                            purchase_id,
                            amount_inr,
                            final_response.refund.reason,
                            now_iso,
                        ),
                    )
                except sqlite3.IntegrityError:
                    # Cross-ticket duplicate purchase refund blocked atomically by DB constraint.
                    final_response = final_response.model_copy(
                        update={
                            "refund": RefundDecision(
                                decision=RefundDecisionType.PENDING_HUMAN_REVIEW,
                                amount_inr=0,
                                target_purchase_id=purchase_id,
                                reason=(
                                    f"Purchase {purchase_id} already has a recorded refund; "
                                    "blocked duplicate refund and escalated for human review."
                                ),
                            ),
                            "needs_human": True,
                        }
                    )

            updated = conn.execute(
                """
                UPDATE triage_records
                SET status = 'completed',
                    completed_at = ?,
                    category = ?,
                    severity = ?,
                    needs_human = ?,
                    confidence = ?,
                    degraded = ?,
                    response_json = ?
                WHERE ticket_id = ?
                  AND status = 'processing'
                  AND attempt_token = ?;
                """,
                (
                    now_iso,
                    final_response.category.value,
                    final_response.severity.value,
                    1 if final_response.needs_human else 0,
                    final_response.confidence,
                    1 if final_response.degraded else 0,
                    final_response.model_dump_json(),
                    ticket_id,
                    attempt_token,
                ),
            )
            if updated.rowcount != 1:
                conn.execute("ROLLBACK;")
                raise StaleFenceError(f"Lost fencing token during final update for {ticket_id}")

            conn.execute("COMMIT;")
            return final_response
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def mark_failed(self, ticket_id: str, attempt_token: int) -> None:
        """Release a processing claim as failed if the matching attempt_token still holds it."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE triage_records
                SET status = 'failed'
                WHERE ticket_id = ?
                  AND status = 'processing'
                  AND attempt_token = ?;
                """,
                (ticket_id, attempt_token),
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def count_refunds(self) -> int:
        """Helper for diagnostics and testing."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM refund_ledger;").fetchone()
            return int(row["cnt"]) if row else 0
