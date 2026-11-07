"""Payment orchestration: attempts, verification outcomes, and their effects.

The router (browser callbacks, confirm), the reconciler and the admin tools
all settle a payment through `process_verification`, so a payment completes,
promotes its booking and is announced exactly once, whichever path sees the
provider's answer first.
"""

import logging

from prisma import Prisma

from .booking import Notify, promote_hold_after_payment, release_hold_after_failure
from .gateway import (
    CANCELLED,
    COMPLETED,
    FAILED,
    PENDING,
    GatewayError,
    GatewayInitiation,
    GatewayVerification,
    PaymentGateway,
)
from .money import amounts_equal, quantize
from .state import CAPTURED_STATUSES, InvalidTransition, status_of, transition_payment

logger = logging.getLogger(__name__)

# PaymentAttempt.status values.
ATTEMPT_INITIATED = "INITIATED"
ATTEMPT_SUPERSEDED = "SUPERSEDED"


def _request_ref(payment_id: str, attempt_no: int) -> str:
    # The first attempt keeps the bare payment id, which is what every
    # in-flight eSewa checkout and the web callback route already use.
    return payment_id if attempt_no == 1 else f"{payment_id}-{attempt_no}"


async def start_attempt(
    db: Prisma, payment, gateway: PaymentGateway, payload: dict
) -> GatewayInitiation:
    """Hand the payment to its gateway as a new attempt.

    Earlier open attempts are marked SUPERSEDED (they can still settle if the
    patient finishes them -- see the duplicate-charge guard below). Raises
    whatever the gateway raises, after recording the failed attempt.
    """
    previous = await db.paymentattempt.count(where={"paymentId": payment.id})
    attempt_no = (previous or 0) + 1
    request_ref = _request_ref(payment.id, attempt_no)
    if previous:
        await db.paymentattempt.update_many(
            where={"paymentId": payment.id, "status": ATTEMPT_INITIATED},
            data={"status": ATTEMPT_SUPERSEDED},
        )
    attempt = await db.paymentattempt.create(
        data={
            "paymentId": payment.id,
            "attemptNo": attempt_no,
            "provider": gateway.name,
            "requestRef": request_ref,
        }
    )
    try:
        initiation = await gateway.initiate(db, payment, payload, request_ref=request_ref)
    except Exception as exc:
        await db.paymentattempt.update(
            where={"id": attempt.id},
            data={"status": FAILED, "failureReason": str(exc)[:500]},
        )
        logger.warning(
            "Payment %s attempt %s failed to initiate on %s: %s",
            payment.id, attempt_no, gateway.name, type(exc).__name__,
        )
        raise
    if initiation.provider_ref:
        await db.paymentattempt.update(
            where={"id": attempt.id}, data={"providerRef": initiation.provider_ref}
        )
    return initiation


async def find_attempt_by_reference(db: Prisma, provider: str, ref: str):
    """The stored attempt a callback reference belongs to, or None."""
    if not ref:
        return None
    return await db.paymentattempt.find_first(
        where={
            "provider": provider,
            "OR": [{"requestRef": ref}, {"providerRef": ref}],
        }
    )


async def resolve_callback_payment(db: Prisma, gateway: PaymentGateway, params: dict):
    """Find the payment (and attempt) a gateway callback is about.

    The reference in the callback is only a lookup key: it must match an
    attempt we issued. Payments created before attempts were recorded fall
    back to the identifiers they used (eSewa: the payment id; Khalti: the
    pidx stored in transactionRef). Returns `(payment, attempt)`, either None.
    """
    ref = gateway.callback_reference(params)
    if not ref:
        return None, None
    attempt = await find_attempt_by_reference(db, gateway.name, ref)
    if attempt:
        payment = await db.payment.find_unique(where={"id": attempt.paymentId})
        return payment, attempt
    if gateway.name == "esewa":
        payment = await db.payment.find_unique(where={"id": ref})
    else:
        payment = await db.payment.find_first(
            where={"transactionRef": ref, "method": gateway.name.upper()}
        )
    return payment, None


async def _mark_attempt(db: Prisma, attempt, status: str, reason: str | None = None) -> None:
    if attempt is None:
        return
    try:
        await db.paymentattempt.update(
            where={"id": attempt.id},
            data={"status": status, "failureReason": (reason or "")[:500] or None},
        )
    except Exception:
        logger.exception("Could not update payment attempt %s", attempt.id)


async def _announce_completion(db: Prisma, payment) -> None:
    from app.services.notification import log_admin_notification

    await log_admin_notification(
        db,
        category="payment",
        message=(
            f"Payment {payment.id} completed via {payment.method} "
            f"(Rs {quantize(payment.amount):,.0f})"
        ),
        action_type="payment",
        action_id=payment.id,
    )


async def _flag_duplicate_charge(db: Prisma, payment, verification, attempt) -> None:
    """A second attempt of an already-settled payment was paid as well: the
    patient was charged twice. The payment cannot absorb it (refunds are
    capped at its amount), so it goes to an admin with the reference."""
    from app.services.notification import log_admin_notification

    logger.warning(
        "Duplicate charge on payment %s: provider txn %s (settled txn %s)",
        payment.id, verification.ref, getattr(payment, "providerTxnId", None),
    )
    await log_admin_notification(
        db,
        category="refund",
        message=(
            f"Payment {payment.id} was paid twice — extra {payment.method} "
            f"transaction {verification.ref} must be refunded in the merchant panel."
        ),
        action_type="refund",
        action_id=payment.id,
    )
    await _mark_attempt(db, attempt, COMPLETED, "duplicate charge — refund required")


async def process_verification(
    db: Prisma,
    payment,
    gateway: PaymentGateway,
    verification: GatewayVerification,
    *,
    source: str,
    actor_id: str | None = None,
    attempt=None,
    notify: Notify | None = None,
):
    """Apply a provider's verdict to a payment and its booking.

    Returns `(payment, result)`, where result is the new status, or
    "CONFLICT" / "REFUND_REQUIRED" when the money arrived but the booking
    could not be honoured. Out-of-order verdicts (a FAILED after a COMPLETED)
    are not allowed by the state machine and leave the payment as it is.
    """
    current = status_of(payment)
    target = verification.status

    if target == COMPLETED and verification.amount is not None and not amounts_equal(
        verification.amount, payment.amount
    ):
        # Gateways check this themselves; this is the backstop.
        target = FAILED
        verification = GatewayVerification(FAILED, detail="Provider amount mismatch")

    if current in CAPTURED_STATUSES:
        # Money is already captured. A late failure/cancel for it is an
        # out-of-order event and changes nothing; a second success for a
        # *different* transaction means the patient paid twice.
        settled_txn = getattr(payment, "providerTxnId", None)
        if (
            target == COMPLETED
            and verification.ref
            and settled_txn
            and verification.ref != settled_txn
        ):
            await _flag_duplicate_charge(db, payment, verification, attempt)
        return payment, "already_completed"

    if target == PENDING:
        return payment, PENDING

    data: dict = {}
    if target == COMPLETED:
        data["provider"] = gateway.name
        if verification.ref:
            data["providerTxnId"] = verification.ref
            data["transactionRef"] = verification.ref

    try:
        payment, changed = await transition_payment(
            db, payment, target,
            source=source, actor_id=actor_id,
            detail=verification.detail, data=data,
        )
    except InvalidTransition as exc:
        logger.info("Ignoring %s verdict for payment %s: %s", source, payment.id, exc)
        return payment, status_of(payment)
    except Exception as exc:
        if type(exc).__name__ != "UniqueViolationError":
            raise
        # This provider transaction already settled a different payment.
        logger.warning(
            "Provider txn %s already used; refusing it for payment %s",
            verification.ref, payment.id,
        )
        payment, changed = await transition_payment(
            db, payment, FAILED, source=source, actor_id=actor_id,
            detail="Provider transaction already used by another payment",
        )
        target = FAILED

    await _mark_attempt(db, attempt, target, verification.detail)

    if not changed:
        # Someone else applied this (or a conflicting) verdict first; they ran
        # the follow-ups. Report where the payment actually is.
        now = status_of(payment)
        return payment, ("already_completed" if now == COMPLETED else now)

    if target in (FAILED, CANCELLED):
        # A failed or cancelled gateway payment frees its tentative slot at once,
        # so a failure never leaves the time looking booked.
        await release_hold_after_failure(db, payment)
        return payment, target

    await _announce_completion(db, payment)
    # The slot was never locked while the payment was pending — promote the
    # hold to a real booking now, or flag a conflict if the slot got taken.
    promote_result = await promote_hold_after_payment(db, payment, notify)
    if promote_result in ("CONFLICT", "REFUND_REQUIRED"):
        return payment, promote_result
    return payment, COMPLETED


async def verify_with_provider(
    db: Prisma, payment, gateway: PaymentGateway, params: dict, attempt=None
) -> GatewayVerification:
    """Ask the gateway about this payment, bound to the attempt the callback
    belongs to. GatewayError propagates: the caller answers 502 and the
    payment stays as it was for reconciliation to re-check."""
    expected_ref = None
    if attempt is not None:
        expected_ref = attempt.requestRef if gateway.name == "esewa" else attempt.providerRef
    try:
        return await gateway.verify(db, payment, params, expected_ref=expected_ref)
    except GatewayError as exc:
        logger.warning("Verification of payment %s on %s failed: %s", payment.id, gateway.name, exc)
        raise
