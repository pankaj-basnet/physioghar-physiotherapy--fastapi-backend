"""Refund execution: approval and the money going back are separate steps.

    Refund case:   PENDING ──approve──▶ PROCESSING ──admin pays──▶ COMPLETED
                      │        │             │
                      │        └▶ APPROVED   └──could not send──▶ FAILED ──retry──▶ PROCESSING
                      │       (no payout details yet)
                      └──deny──▶ DENIED
    Payment:       COMPLETED ──▶ REFUND_PENDING ──▶ PARTIALLY_REFUNDED / REFUNDED
                                       └──(failed)──▶ back to what it was

Every refund is paid by hand: an admin claims the case, sends the money to the
wallet the patient gave, and records the payment reference. Calling a provider's
refund API is kept behind REFUNDS_AUTO_EXECUTE and is off by default.

A refund can never exceed what was captured minus what was already refunded.
"""

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from prisma import Prisma

from app import settings
from app.clock import nepal_today
# PAYOUT_METHODS: how an admin can have sent the money. BANK is only for
# older cases.
from app.models.refund import PAYOUT_METHODS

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

PROOF_URL_PREFIX = "/api/v1/uploads/evidence/"

_CLEARED_DESTINATION = {
    "refundWalletMobile": None,
    "refundAccountName": None,
    "refundBankName": None,
    "refundAccountNumber": None,
}


class RefundError(Exception):
    """A refund that cannot proceed. `code` maps to an HTTP status."""

    def __init__(self, message: str, code: int = 409):
        self.code = code
        super().__init__(message)


def has_destination(refund) -> bool:
    """Whether the case says where to send the money."""
    return bool(
        getattr(refund, "refundWalletMobile", None)
        or getattr(refund, "refundAccountNumber", None)
    )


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
    """Start the payout of an approved refund. Returns a summary dict.

    Safe to call again after a FAILED attempt; refuses while one is still
    PROCESSING, so the same money is never sent twice.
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
    automatic = settings.refunds_auto_execute
    if not automatic and not has_destination(refund):
        raise RefundError("This refund has no payout details yet.")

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
    if automatic and not is_full and gateway.supports_refund and not gateway.supports_partial_refund:
        raise RefundError(f"{gateway.name} only supports full refunds.", 400)

    previous_payment_status = status_of(payment)
    # All or nothing: a crash here must not leave a case PROCESSING with no
    # transaction, which nothing could then finish.
    async with db.tx() as tx:
        # Compare-and-set, so two admins clicking at once cannot both start it.
        claimed = await tx.refund.update_many(
            where={"id": refund.id, "status": refund_status}, data={"status": "PROCESSING"}
        )
        if not claimed:
            raise RefundError("This refund is already being processed.")
        payment, _ = await transition_payment(
            tx, payment, REFUND_PENDING, source="refund", actor_id=actor_id,
            detail=f"refund {refund.id}",
        )
        txn = await tx.refundtransaction.create(
            data={
                "refundId": refund.id,
                "paymentId": payment.id,
                "provider": gateway.name,
                "amount": amount,
                "currency": payment.currency or "NPR",
                "actorId": actor_id,
                "destinationMethod": getattr(refund, "refundMethod", None),
                "destinationMobile": getattr(refund, "refundWalletMobile", None),
                "destinationName": getattr(refund, "refundAccountName", None),
            }
        )

    if not automatic:
        logger.info("Refund %s is waiting for an admin to pay it", refund.id)
        return {"status": "PROCESSING", "manual": True, "transactionId": txn.id,
                "detail": "Send this refund using the details on the case, then record it."}

    # A gateway can only pay back the wallet that paid. A patient who asked for
    # the money somewhere else is paid by hand, or it would land in the wrong place.
    requested = getattr(refund, "refundMethod", None)
    if requested and requested != str(payment.method).upper():
        logger.info("Refund %s goes to %s, not the original payment", refund.id, requested)
        return {"status": "PROCESSING", "manual": True, "transactionId": txn.id,
                "detail": f"The patient asked for this refund to {requested}. Send it by "
                          "hand using the details on the case, then mark it completed."}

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


async def _complete(
    db, refund, payment, txn, amount, provider_refund_id, actor_id, details: dict | None = None
):
    refunded_total = quantize(to_decimal(payment.amountRefunded or 0) + amount)
    target = REFUNDED if refunded_total >= quantize(payment.amount) else PARTIALLY_REFUNDED
    # The three records move together, and only once: the first writer wins.
    async with db.tx() as tx:
        recorded = await tx.refundtransaction.update_many(
            where={"id": txn.id, "status": "PROCESSING"},
            data={"status": COMPLETED, "providerRefundId": provider_refund_id, **(details or {})},
        )
        if not recorded:
            raise RefundError("This refund has already been recorded.")
        await transition_payment(
            tx, payment, target, source="refund", actor_id=actor_id,
            detail=f"refund {refund.id}", data={"amountRefunded": refunded_total},
        )
        await tx.refund.update(
            where={"id": refund.id},
            data={"status": COMPLETED, "resolvedAt": datetime.now(timezone.utc)},
        )
    if target == REFUNDED and getattr(payment, "sessionId", None):
        await _reverse_referral_award(db, payment.sessionId)


async def _reverse_referral_award(db, session_id: str) -> None:
    """A referral paid for a visit whose money all went back is taken back."""
    from app.services.points import reverse_for_session
    from app.services.therapist_credits import reverse_therapist_session_credits

    try:
        await reverse_for_session(db, session_id, "Session refunded")
    except Exception:
        logger.exception("Could not reverse the referral award for session %s", session_id)

    try:
        await reverse_therapist_session_credits(db, session_id)
    except Exception:
        logger.exception("Could not reverse therapist credits for session %s", session_id)


async def _fail(db, refund, payment, txn, previous_status, error, actor_id, refund_fields=None):
    async with db.tx() as tx:
        await tx.refundtransaction.update(
            where={"id": txn.id}, data={"status": FAILED, "failureReason": (error or "")[:500]}
        )
        # Back to what was captured before this refund started.
        await transition_payment(tx, payment, previous_status, source="refund",
                                 actor_id=actor_id, detail=f"refund {refund.id} failed")
        await tx.refund.update(
            where={"id": refund.id}, data={"status": FAILED, **(refund_fields or {})}
        )


async def _open_transaction(db: Prisma, refund_id: str):
    """The case and the payout in progress on it."""
    refund = await db.refund.find_unique(where={"id": refund_id})
    if not refund:
        raise RefundError("Refund not found", 404)
    if status_of(refund) != "PROCESSING":
        raise RefundError("This refund is not waiting to be paid.")
    txn = await db.refundtransaction.find_first(
        where={"refundId": refund.id, "status": "PROCESSING"},
        order={"createdAt": "desc"},
    )
    if not txn:
        raise RefundError("No refund execution is in progress for this case.")
    return refund, txn


async def claim_payout(db: Prisma, refund_id: str, *, actor_id: str) -> dict:
    """An admin takes a payout, so nobody else sends the same money."""
    _, txn = await _open_transaction(db, refund_id)
    if getattr(txn, "claimedBy", None) == actor_id:
        return {"status": "PROCESSING", "claimedBy": actor_id, "transactionId": txn.id}
    won = await db.refundtransaction.update_many(
        where={"id": txn.id, "status": "PROCESSING", "claimedBy": None},
        data={"claimedBy": actor_id, "claimedAt": datetime.now(timezone.utc)},
    )
    if not won:
        raise RefundError("Another admin is already paying this refund.")
    return {"status": "PROCESSING", "claimedBy": actor_id, "transactionId": txn.id}


async def release_payout(db: Prisma, refund_id: str) -> dict:
    """Hand a claimed payout back, for example when the admin is not able to
    finish it. Any admin can, so a case is never stuck on someone who has left."""
    _, txn = await _open_transaction(db, refund_id)
    await db.refundtransaction.update_many(
        where={"id": txn.id, "status": "PROCESSING"},
        data={"claimedBy": None, "claimedAt": None},
    )
    return {"status": "PROCESSING", "claimedBy": None, "transactionId": txn.id}


def _require_claim(txn, actor_id: str) -> None:
    if getattr(txn, "claimedBy", None) != actor_id:
        raise RefundError("Claim this refund before recording what happened to it.")


async def mark_refund_completed(
    db: Prisma,
    refund_id: str,
    *,
    actor_id: str,
    provider_refund_id: str | None = None,
    paid_via: str | None = None,
    paid_on: date | None = None,
    proof_url: str | None = None,
    admin_note: str | None = None,
    payee_name_confirmed: bool = False,
) -> dict:
    """An admin records the payout they just made. The reference is what lets
    anyone trace the money later, so only cash can go without one."""
    refund, txn = await _open_transaction(db, refund_id)
    _require_claim(txn, actor_id)

    via = (paid_via or getattr(refund, "refundMethod", None) or "").upper()
    if via not in PAYOUT_METHODS:
        raise RefundError("Choose how this refund was paid.", 400)
    reference = (provider_refund_id or "").strip() or None
    note = (admin_note or "").strip() or None
    if via == "CASH":
        if not note:
            raise RefundError("Add a note saying who the cash was given to.", 400)
    else:
        if not reference:
            raise RefundError("Enter the payment reference.", 400)
        if not payee_name_confirmed:
            raise RefundError("Confirm the account is in the patient's name.", 400)
    if proof_url and not proof_url.startswith(PROOF_URL_PREFIX):
        raise RefundError("That proof could not be attached. Please add it again.", 400)
    day = paid_on or nepal_today()
    if day > nepal_today():
        raise RefundError("The payment date cannot be in the future.", 400)

    if reference:
        used = await db.refundtransaction.find_first(
            where={"paidVia": via, "providerRefundId": reference}
        )
        if used and used.id != txn.id:
            raise RefundError("That reference has already been used on another refund.")

    payment = await db.payment.find_unique(where={"id": txn.paymentId})
    details = {
        "paidVia": via,
        "paidAt": datetime(day.year, day.month, day.day, tzinfo=timezone.utc),
        "proofUrl": proof_url,
        "adminNote": note,
        "payeeNameConfirmed": payee_name_confirmed,
    }
    try:
        await _complete(
            db, refund, payment, txn, quantize(txn.amount), reference, actor_id, details
        )
    except Exception as exc:
        if type(exc).__name__ == "UniqueViolationError":
            raise RefundError("That reference has already been used on another refund.") from exc
        raise
    return {"status": "COMPLETED", "transactionId": txn.id, "manual": True}


async def mark_refund_failed(
    db: Prisma,
    refund_id: str,
    *,
    actor_id: str,
    reason: str | None = None,
    details_wrong: bool = False,
) -> dict:
    """An admin could not send a payout. When the patient's details were the
    problem they are cleared, so the patient is asked for them again."""
    refund, txn = await _open_transaction(db, refund_id)
    _require_claim(txn, actor_id)
    payment = await db.payment.find_unique(where={"id": txn.paymentId})
    previous = PARTIALLY_REFUNDED if to_decimal(payment.amountRefunded or 0) > 0 else COMPLETED
    await _fail(
        db, refund, payment, txn, previous, reason or "marked failed by admin", actor_id,
        _CLEARED_DESTINATION if details_wrong else None,
    )
    return {"status": "FAILED", "transactionId": txn.id, "manual": True}
