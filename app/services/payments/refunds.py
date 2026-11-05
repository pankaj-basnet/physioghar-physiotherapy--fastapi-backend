"""Refund execution: approval and the money going back are separate steps.

    Refund case:   PENDING ──approve──▶ PROCESSING ──provider ok──▶ COMPLETED
                      │                     │
                      └──deny──▶ DENIED     └──provider error──▶ FAILED ──retry──▶ PROCESSING
    Payment:       COMPLETED ──▶ REFUND_PENDING ──▶ PARTIALLY_REFUNDED / REFUNDED
                                       └──(failed)──▶ back to what it was

Rails with a refund API (Khalti) are executed here. Rails without one (eSewa,
cash) stay PROCESSING until an admin records that the money was returned in
the merchant panel / in person (`mark_refund_completed`).

A refund can never exceed what was captured minus what was already refunded.
"""

import logging
from decimal import Decimal

from prisma import Prisma

from .gateway import (
    COMPLETED,
    FAILED,
    PARTIALLY_REFUNDED,
    REFUND_PENDING,
    REFUNDED,
    GatewayConfigError,
    GatewayUnsupported,
)
from .money import quantize, to_decimal
from .registry import get_gateway
from .state import status_of, transition_payment

logger = logging.getLogger(__name__)

REFUNDABLE_PAYMENT_STATUSES = {COMPLETED, PARTIALLY_REFUNDED}


class RefundError(Exception):
    """A refund that cannot proceed. `code` maps to an HTTP status."""

    def __init__(self, message: str, code: int = 409):
        self.code = code
        super().__init__(message)


async def refundable_amount(db: Prisma, payment) -> Decimal:
    """Captured minus refunded minus refunds still in flight."""
    in_flight = await db.refundtransaction.find_many(
        where={"paymentId": payment.id, "status": "PROCESSING"}
    )
    pending = sum((to_decimal(t.amount) for t in in_flight or []), Decimal("0"))
    refunded = to_decimal(getattr(payment, "amountRefunded", 0) or 0)
    return quantize(to_decimal(payment.amount) - refunded - pending)


async def _payment_for(db: Prisma, refund):
    payment_id = getattr(refund, "paymentId", None)
    if not payment_id:
        raise RefundError(
            "This refund is not linked to a payment, so it can only be resolved "
            "by hand. Link the payment first.",
        )
    payment = await db.payment.find_unique(where={"id": payment_id})
    if not payment:
        raise RefundError("The payment for this refund no longer exists.", 404)
    return payment


async def execute_refund(db: Prisma, refund_id: str, *, actor_id: str | None = None) -> dict:
    """Send an approved refund to the provider. Returns a summary dict.

    Safe to call again after a FAILED attempt; refuses while one is still
    PROCESSING, so a slow provider is never asked twice for the same money.
    """
    refund = await db.refund.find_unique(where={"id": refund_id})
    if not refund:
        raise RefundError("Refund not found", 404)
    refund_status = status_of(refund)
    if refund_status not in ("APPROVED", "PENDING", "FAILED"):
        raise RefundError(f"A {refund_status.lower()} refund cannot be executed.")

    payment = await _payment_for(db, refund)
    if status_of(payment) not in REFUNDABLE_PAYMENT_STATUSES:
        raise RefundError(
            f"Payment is {status_of(payment)}; only captured payments can be refunded."
        )

    amount = quantize(refund.amount)
    if amount <= 0:
        raise RefundError("Refund amount must be positive.", 400)
    available = await refundable_amount(db, payment)
    if amount > available:
        raise RefundError(
            f"Refund of {amount} exceeds the refundable {available} on this payment.", 400
        )

    gateway = get_gateway(payment.method)
    is_full = amount == quantize(to_decimal(payment.amount) - to_decimal(payment.amountRefunded or 0))
    if not is_full and gateway.supports_refund and not gateway.supports_partial_refund:
        raise RefundError(f"{gateway.name} only supports full refunds.", 400)

    # Claim the refund (compare-and-set), so two admins clicking at once
    # cannot both send it to the provider.
    claimed = await db.refund.update_many(
        where={"id": refund.id, "status": refund_status}, data={"status": "PROCESSING"}
    )
    if not claimed:
        raise RefundError("This refund is already being processed.")

    previous_payment_status = status_of(payment)
    payment, _ = await transition_payment(
        db, payment, REFUND_PENDING, source="refund", actor_id=actor_id,
        detail=f"refund {refund.id}",
    )
    txn = await db.refundtransaction.create(
        data={
            "refundId": refund.id,
            "paymentId": payment.id,
            "provider": gateway.name,
            "amount": amount,
            "currency": payment.currency or "NPR",
            "actorId": actor_id,
        }
    )

    if not gateway.supports_refund:
        logger.info("Refund %s on %s needs manual execution", refund.id, gateway.name)
        return {"status": "PROCESSING", "manual": True, "transactionId": txn.id,
                "detail": f"{gateway.name} has no refund API — return the money in "
                          "the merchant panel (or in person), then mark it completed."}

    try:
        result = await gateway.refund(payment, amount, reason=str(refund.reason))
    except (GatewayConfigError, GatewayUnsupported) as exc:
        result = None
        error = str(exc)
    else:
        error = result.detail

    if result is not None and result.status == COMPLETED:
        await _complete(db, refund, payment, txn, amount, result.provider_refund_id, actor_id)
        return {"status": "COMPLETED", "manual": False, "transactionId": txn.id}

    if result is not None and result.status not in (COMPLETED, FAILED):
        # Outcome unknown (timeout after sending). Leave it PROCESSING; an
        # admin checks the merchant panel and marks it completed or failed.
        logger.warning("Refund %s outcome unknown: %s", refund.id, error)
        return {"status": "PROCESSING", "manual": True, "transactionId": txn.id,
                "detail": error}

    logger.warning("Refund %s failed on %s: %s", refund.id, gateway.name, error)
    await _fail(db, refund, payment, txn, previous_payment_status, error, actor_id)
    return {"status": "FAILED", "manual": False, "transactionId": txn.id, "detail": error}


async def _complete(db, refund, payment, txn, amount, provider_refund_id, actor_id):
    from datetime import datetime, timezone

    await db.refundtransaction.update(
        where={"id": txn.id},
        data={"status": COMPLETED, "providerRefundId": provider_refund_id},
    )
    refunded_total = quantize(to_decimal(payment.amountRefunded or 0) + amount)
    target = REFUNDED if refunded_total >= quantize(payment.amount) else PARTIALLY_REFUNDED
    await transition_payment(
        db, payment, target, source="refund", actor_id=actor_id,
        detail=f"refund {refund.id}", data={"amountRefunded": refunded_total},
    )
    await db.refund.update(
        where={"id": refund.id},
        data={"status": COMPLETED, "resolvedAt": datetime.now(timezone.utc)},
    )


async def _fail(db, refund, payment, txn, previous_status, error, actor_id):
    await db.refundtransaction.update(
        where={"id": txn.id}, data={"status": FAILED, "failureReason": (error or "")[:500]}
    )
    # Back to what was captured before this refund started.
    await transition_payment(db, payment, previous_status, source="refund",
                             actor_id=actor_id, detail=f"refund {refund.id} failed")
    await db.refund.update(where={"id": refund.id}, data={"status": FAILED})


async def mark_refund_completed(
    db: Prisma, refund_id: str, *, actor_id: str, provider_refund_id: str | None = None
) -> dict:
    """An admin records that a manually executed refund (eSewa merchant panel,
    cash handed back, or a timed-out API call they checked) went through."""
    refund = await db.refund.find_unique(where={"id": refund_id})
    if not refund:
        raise RefundError("Refund not found", 404)
    if status_of(refund) != "PROCESSING":
        raise RefundError("Only a refund in processing can be marked completed.")
    txn = await db.refundtransaction.find_first(
        where={"refundId": refund.id, "status": "PROCESSING"},
        order={"createdAt": "desc"},
    )
    if not txn:
        raise RefundError("No refund execution is in progress for this case.")
    payment = await db.payment.find_unique(where={"id": txn.paymentId})
    await _complete(db, refund, payment, txn, quantize(txn.amount),
                    provider_refund_id, actor_id)
    return {"status": "COMPLETED", "transactionId": txn.id}


async def mark_refund_failed(
    db: Prisma, refund_id: str, *, actor_id: str, reason: str | None = None
) -> dict:
    """An admin records that a refund in processing did not go through."""
    refund = await db.refund.find_unique(where={"id": refund_id})
    if not refund:
        raise RefundError("Refund not found", 404)
    if status_of(refund) != "PROCESSING":
        raise RefundError("Only a refund in processing can be marked failed.")
    txn = await db.refundtransaction.find_first(
        where={"refundId": refund.id, "status": "PROCESSING"},
        order={"createdAt": "desc"},
    )
    if not txn:
        raise RefundError("No refund execution is in progress for this case.")
    payment = await db.payment.find_unique(where={"id": txn.paymentId})
    previous = PARTIALLY_REFUNDED if to_decimal(payment.amountRefunded or 0) > 0 else COMPLETED
    await _fail(db, refund, payment, txn, previous, reason or "marked failed by admin", actor_id)
    return {"status": "FAILED", "transactionId": txn.id}
