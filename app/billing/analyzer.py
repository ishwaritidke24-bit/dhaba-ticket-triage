"""Deterministic billing fact extraction from trusted purchases[] data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from app.schemas import Purchase, PurchaseStatus, PurchaseType, TicketIn


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class BillingFacts:
    """Trusted billing snapshot derived strictly from ticket.purchases and timestamps."""

    total_purchases: int
    successful_purchases: tuple[Purchase, ...]
    successful_renewals: tuple[Purchase, ...]
    initiated_purchases: tuple[Purchase, ...]
    failed_purchases: tuple[Purchase, ...]
    latest_purchase: Purchase | None
    latest_successful_renewal: Purchase | None
    total_successful_inr: int
    hours_since_latest_renewal: float | None
    has_recent_duplicate_successful_renewals: bool
    has_recent_failed_with_successful: bool
    has_failed_latest_with_usage: bool
    has_initiated_renewal: bool
    has_initiated_renewal_after_successful: bool
    has_failed_renewal_after_successful: bool
    missing_trial_record: bool
    trial_only_with_renewal_opens: bool


def analyze_billing(ticket: TicketIn) -> BillingFacts:
    """Extract deterministic billing facts and anomalies without consulting ticket prose."""
    received_utc = _to_utc(ticket.received_at)

    # Sort deterministically by timestamp then purchase id; ignore purchases dated after ticket arrival.
    ordered = sorted(
        (p for p in ticket.purchases if _to_utc(p.at) <= received_utc),
        key=lambda p: (_to_utc(p.at), p.id),
    )

    successful = tuple(p for p in ordered if p.status == PurchaseStatus.SUCCESSFUL)
    successful_renewals = tuple(p for p in successful if p.type == PurchaseType.RENEWAL)
    initiated = tuple(p for p in ordered if p.status == PurchaseStatus.INITIATED)
    failed = tuple(p for p in ordered if p.status == PurchaseStatus.FAILED)

    latest_purchase = ordered[-1] if ordered else None
    latest_successful_renewal = successful_renewals[-1] if successful_renewals else None

    hours_since_latest_renewal: float | None = None
    if latest_successful_renewal is not None:
        delta = received_utc - _to_utc(latest_successful_renewal.at)
        hours_since_latest_renewal = round(delta.total_seconds() / 3600.0, 2)

    has_recent_duplicate_successful_renewals = False
    if len(successful_renewals) >= 2:
        prev_r = successful_renewals[-2]
        curr_r = successful_renewals[-1]
        gap_hours = (_to_utc(curr_r.at) - _to_utc(prev_r.at)).total_seconds() / 3600.0
        if gap_hours <= 48.0:
            has_recent_duplicate_successful_renewals = True

    has_recent_failed_with_successful = False
    if failed and successful_renewals:
        last_failed = failed[-1]
        last_succ = successful_renewals[-1]
        gap_hours = abs((_to_utc(last_succ.at) - _to_utc(last_failed.at)).total_seconds()) / 3600.0
        if gap_hours <= 24.0:
            has_recent_failed_with_successful = True

    has_failed_latest_with_usage = (
        latest_purchase is not None
        and latest_purchase.status == PurchaseStatus.FAILED
        and ticket.app_opens_since_renewal > 0
    )

    has_initiated_renewal = any(p.type == PurchaseType.RENEWAL for p in initiated)
    has_initiated_renewal_after_successful = any(
        p.type == PurchaseType.RENEWAL
        and (
            latest_successful_renewal is None
            or _to_utc(p.at) >= _to_utc(latest_successful_renewal.at)
        )
        for p in initiated
    )
    has_failed_renewal_after_successful = (
        latest_successful_renewal is not None
        and any(
            p.type == PurchaseType.RENEWAL
            and _to_utc(p.at) > _to_utc(latest_successful_renewal.at)
            for p in failed
        )
    )
    has_any_trial = any(p.type == PurchaseType.TRIAL for p in ordered)
    missing_trial_record = bool(ordered) and not has_any_trial
    has_any_renewal = any(p.type == PurchaseType.RENEWAL for p in ordered)
    trial_only_with_renewal_opens = (
        bool(ordered) and not has_any_renewal and ticket.app_opens_since_renewal > 0
    )

    return BillingFacts(
        total_purchases=len(ordered),
        successful_purchases=successful,
        successful_renewals=successful_renewals,
        initiated_purchases=initiated,
        failed_purchases=failed,
        latest_purchase=latest_purchase,
        latest_successful_renewal=latest_successful_renewal,
        total_successful_inr=sum(p.amount_inr for p in successful),
        hours_since_latest_renewal=hours_since_latest_renewal,
        has_recent_duplicate_successful_renewals=has_recent_duplicate_successful_renewals,
        has_recent_failed_with_successful=has_recent_failed_with_successful,
        has_failed_latest_with_usage=has_failed_latest_with_usage,
        has_initiated_renewal=has_initiated_renewal,
        has_initiated_renewal_after_successful=has_initiated_renewal_after_successful,
        has_failed_renewal_after_successful=has_failed_renewal_after_successful,
        missing_trial_record=missing_trial_record,
        trial_only_with_renewal_opens=trial_only_with_renewal_opens,
    )
