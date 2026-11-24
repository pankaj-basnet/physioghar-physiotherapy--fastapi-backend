"""Reconciliation: re-check unsettled payments against the provider.

Runs from `scripts/reconcile-payments.py` (cron) or POST /payments/reconcile
(admin). It asks the provider -- never the browser -- about:

1. gateway payments still PENDING whose latest attempt is older than
   PAYMENT_RECONCILE_AFTER_MINUTES (the patient closed the tab, the callback
   never came, or verification hit a network error);
2. gateway payments CANCELLED by the hold sweep in the last day, in case the
   money arrived after we gave up (settled late -> refund case);
3. callback events whose processing crashed (RECEIVED/FAILED, < MAX_ATTEMPTS).

Every decision is recorded as a PaymentEvent (eventType "reconcile") with the
provider's answer, whether or not it changed anything. Changes go through the
same `process_verification` as a live callback, so the state machine and the
exactly-once follow-ups hold. Concurrent runs are safe for the same reason.
"""

import logging
from datetime import datetime, timedelta, timezone

from prisma import Prisma

from app import settings

from . import events
from .gateway import CANCELLED, PENDING, GatewayConfigError, GatewayError, GatewayUnsupported
from .registry import get_gateway
from .service import process_verification, repair_stuck_completion
from .state import CAPTURED_STATUSES

logger = logging.getLogger(__name__)

_RECHECK_CANCELLED_WITHIN = timedelta(days=1)


async def _latest_attempt(db: Prisma, payment_id: str):
    return await db.paymentattempt.find_first(
        where={"paymentId": payment_id}, order={"attemptNo": "desc"}
    )


async def reconcile_payment(db: Prisma, payment, notify=None) -> str:
    gateway = get_gateway(payment.method)
    if not gateway.is_configured():
        return "skipped:unconfigured"
    attempt = await _latest_attempt(db, payment.id)
    try:
        verification = await gateway.lookup(db, payment, attempt)
    except (GatewayUnsupported, GatewayConfigError) as exc:
        return f"skipped:{type(exc).__name__}"
    except GatewayError as exc:
        await events.record_event(
            db, provider=gateway.name, event_type="reconcile",
            event_id=f"reconcile:{payment.id}:{datetime.now(timezone.utc).isoformat()}",
            payload={"paymentId": payment.id, "error": str(exc)[:300]},
            payment_id=payment.id,
        )
        return "error"

    before = str(payment.status)
    payment, result = await process_verification(
        db, payment, gateway, verification,
        source="reconcile", attempt=attempt, notify=notify,
    )
    event, _ = await events.record_event(
        db, provider=gateway.name, event_type="reconcile",
        event_id=f"reconcile:{payment.id}:{datetime.now(timezone.utc).isoformat()}",
        payload={
            "paymentId": payment.id,
            "before": before,
            "providerStatus": verification.status,
            "providerRef": verification.ref,
            "detail": verification.detail,
            "result": result,
        },
        payment_id=payment.id,
    )
    await events.finish_event(db, event, events.PROCESSED)
    return result


async def _retry_events(db: Prisma, notify=None) -> int:
    from .registry import all_gateways

    stuck = await db.paymentevent.find_many(
        where={
            "processingStatus": {"in": [events.RECEIVED, events.FAILED]},
            "attempts": {"lt": events.MAX_ATTEMPTS},
            "eventType": "callback",
            "receivedAt": {"lt": datetime.now(timezone.utc) - timedelta(minutes=2)},
        },
        take=50,
    )
    gateways = all_gateways()
    retried = 0
    for event in stuck or []:
        gateway = gateways.get(event.provider)
        payment = (
            await db.payment.find_unique(where={"id": event.paymentId})
            if event.paymentId else None
        )
        if not gateway or not payment:
            await events.finish_event(db, event, events.IGNORED, "no payment or gateway")
            continue
        # The stored payload is redacted (no signature), so it is not replayed
        # as a callback: the provider is asked directly instead.
        try:
            await reconcile_payment(db, payment, notify)
            await events.finish_event(db, event, events.PROCESSED)
        except Exception as exc:
            await events.finish_event(db, event, events.FAILED, str(exc))
        retried += 1
    return retried


async def _repair_stuck_completions(db: Prisma, *, limit: int, notify=None) -> int:
    """Find captured payments whose hold was never promoted and finish them.

    The usual reconciliation query only looks at PENDING/CANCELLED payments, so
    a crash after a compare-and-set left money captured with a hold forever.
    """
    holds = await db.session.find_many(where={"status": "PENDING_HOLD"}, take=limit)
    held_ids = [str(getattr(h, "id", "")) for h in (holds or []) if getattr(h, "id", None)]
    if not held_ids:
        return 0
    payments = await db.payment.find_many(
        where={
            "sessionId": {"in": held_ids},
            "status": {"in": list(CAPTURED_STATUSES)},
        },
        take=limit,
    )
    repaired = 0
    for payment in payments or []:
        try:
            result = await repair_stuck_completion(db, payment, notify)
        except Exception:
            logger.exception("Could not repair completion of payment %s", getattr(payment, "id", "?"))
            continue
        if result == "repaired":
            repaired += 1
    return repaired


async def reconcile(db: Prisma, *, limit: int = 100, notify=None) -> dict:
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(minutes=settings.payment_reconcile_after_minutes)
    summary: dict = {"checked": 0, "results": {}, "eventsRetried": 0}

    candidates = await db.payment.find_many(
        where={
            "provider": {"not": "manual"},
            "OR": [
                {"status": PENDING, "updatedAt": {"lt": stale_before}},
                {"status": CANCELLED, "updatedAt": {"gte": now - _RECHECK_CANCELLED_WITHIN}},
            ],
        },
        order={"updatedAt": "asc"},
        take=limit,
    )
    for payment in candidates or []:
        if get_gateway(payment.method).name in ("manual", "unsupported"):
            continue
        try:
            result = await reconcile_payment(db, payment, notify)
        except Exception:
            logger.exception("Reconciliation of payment %s failed", payment.id)
            result = "error"
        summary["checked"] += 1
        summary["results"][result] = summary["results"].get(result, 0) + 1

    summary["completionsRepaired"] = await _repair_stuck_completions(db, limit=limit, notify=notify)
    summary["eventsRetried"] = await _retry_events(db, notify)
    summary["refundsOverdue"] = await flag_overdue_refunds(db)
    logger.info("Payment reconciliation: %s", summary)
    return summary


async def flag_overdue_refunds(db: Prisma) -> int:
    """Tell admins, once each, about hand-paid refunds still waiting. Returns
    how many were flagged; never stops the reconciliation run."""
    from app.services.notification import log_admin_notification

    cutoff = datetime.now(timezone.utc) - timedelta(hours=settings.refund_overdue_after_hours)
    flagged = 0
    try:
        overdue = await db.refundtransaction.find_many(
            where={"status": "PROCESSING", "createdAt": {"lt": cutoff}, "overdueAlertedAt": None},
            take=100,
        )
        for txn in overdue or []:
            await db.refundtransaction.update(
                where={"id": txn.id}, data={"overdueAlertedAt": datetime.now(timezone.utc)}
            )
            await log_admin_notification(
                db,
                category="refund",
                message=f"Refund of Rs {float(txn.amount):,.0f} is still waiting to be paid",
                action_type="refund",
                action_id=txn.refundId,
            )
            flagged += 1
    except Exception:
        logger.exception("Could not flag overdue refunds")
    return flagged
