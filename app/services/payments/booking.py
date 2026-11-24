"""What a payment's outcome does to its booking.

Moved out of the payments router so reconciliation (which has no request)
settles bookings exactly the way a browser callback does. `notify` is how the
caller delivers "your session is booked": the router backgrounds it, the
reconciler awaits it.
"""

import logging
from typing import Awaitable, Callable

from prisma import Prisma

logger = logging.getLogger(__name__)

Notify = Callable[[str], Awaitable[None] | None]


async def _conflict_and_refund(db: Prisma, payment, held: dict):
    """A paid hold whose slot is gone: cancel it and actually open the refund.

    Cancelling the session used to be the whole branch, so the admin notice
    said "refund required" while no refund case existed.
    """
    from app.services.notification import log_admin_notification
    from app.services.session import update_session
    from app.services.session_lifecycle import after_status_change

    await update_session(db, held["id"], {"status": "CANCELLED"})
    await after_status_change(db, held["id"], "CANCELLED")
    await log_admin_notification(
        db,
        category="refund",
        message=(
            f"Payment {payment.id} settled but its time slot was taken — "
            f"session {held['id']} cancelled; refund required."
        ),
        action_type="refund",
        action_id=payment.id,
    )
    await open_refund_case(
        db, payment, note="Paid but the time slot was taken", strict=True
    )
    return "CONFLICT"


async def promote_hold_after_payment(db: Prisma, payment, notify: Notify | None = None):
    """Lift a PENDING_HOLD session to SCHEDULED once its payment is confirmed.

    Returns "CONFLICT" if another patient took the slot while the hold was
    open (the hold is cancelled and an admin refund is flagged); "COMPLETED"
    when the booking is promoted; None if there is nothing pending.
    """
    from app.services.notification import log_admin_notification
    from app.services.session import get_session, is_slot_booked, update_session
    from app.services.session_lifecycle import after_status_change

    if getattr(payment, "packagePurchaseId", None):
        from app.services.package_purchase import activate_after_payment

        return await activate_after_payment(db, payment, strict=True)
    if not payment.sessionId:
        return None
    held = await get_session(db, payment.sessionId)
    if not held or not held.get("id"):
        return None
    if held.get("status") == "SCHEDULED":
        return None  # already promoted -- a repeated confirm
    if held.get("status") != "PENDING_HOLD":
        # The money arrived for a booking that no longer exists (the hold
        # expired, or the patient cancelled it before paying). The payment is
        # real and stays COMPLETED; what is owed is a refund, and it used to
        # be reported as a plain success with no booking behind it.
        await log_admin_notification(
            db,
            category="refund",
            message=(
                f"Payment {payment.id} settled for session {held['id']}, "
                f"which is {held.get('status')}; refund required."
            ),
            action_type="refund",
            action_id=payment.id,
        )
        await open_refund_case(
            db, payment, note="Paid after the booking had ended", strict=True
        )
        return "REFUND_REQUIRED"
    if await is_slot_booked(
        db,
        held["therapistId"],
        held["date"],
        held["time"],
        exclude_session_id=held["id"],
    ):
        return await _conflict_and_refund(db, payment, held)
    try:
        # The partial unique index on active slots is the real arbiter. Two
        # holds can both pass is_slot_booked; only one may become SCHEDULED.
        await update_session(db, held["id"], {"status": "SCHEDULED"})
    except Exception as exc:
        if type(exc).__name__ != "UniqueViolationError":
            raise
        return await _conflict_and_refund(db, payment, held)
    from types import SimpleNamespace

    from app.services.points import award_referral_for_booking

    await award_referral_for_booking(
        db, SimpleNamespace(id=held["id"], patientId=held.get("patientId"))
    )
    if notify is not None:
        result = notify(held["id"])
        if hasattr(result, "__await__"):
            await result
    return "COMPLETED"


async def release_hold_after_failure(db: Prisma, payment) -> None:
    """Free a tentative slot the moment its gateway payment fails or cancels.

    A PENDING_HOLD never locks the slot (see `is_slot_booked` and the partial
    unique index), but leaving it until the 20-minute sweep means the patient's
    session list keeps a ghost booking and any reader that does not know to
    exclude holds could still treat the time as taken. Cancelling it now makes
    the release immediate and unambiguous: the slot is booked on success only.
    """
    from app.services.session import get_session, update_session
    from app.services.session_lifecycle import after_status_change

    if getattr(payment, "packagePurchaseId", None):
        from app.services.package_purchase import release_after_failure

        await release_after_failure(db, payment)
        return
    if not payment.sessionId:
        return
    held = await get_session(db, payment.sessionId)
    if not held or held.get("status") != "PENDING_HOLD":
        return
    await update_session(db, held["id"], {"status": "CANCELLED"})
    await after_status_change(db, held["id"], "CANCELLED")


async def open_refund_case(
    db: Prisma,
    payment,
    *,
    note: str | None = None,
    amount=None,
    reason: str = "CANCELLATION",
    source: str = "SYSTEM",
    strict: bool = False,
):
    """Open a PENDING refund case for captured money whose booking is gone.

    Refunds everything still held unless `amount` asks for less. Idempotent:
    one open case per payment; a finished partial refund does not block a case
    for the remainder. The case only *asks* for a refund; an admin still
    approves it and the provider still has to execute it (refunds.py). Never
    raises.
    """
    from app.services.payments.money import quantize, to_decimal
    from app.services.refund import OPEN_CASE_STATUSES

    try:
        existing = await db.refund.find_first(
            where={"paymentId": payment.id, "status": {"in": OPEN_CASE_STATUSES}}
        )
        if existing:
            return existing
        refundable = to_decimal(payment.amount) - to_decimal(
            getattr(payment, "amountRefunded", 0) or 0
        )
        if amount is not None:
            refundable = min(refundable, quantize(amount))
        if refundable <= 0:
            return None
        refund = await db.refund.create(
            data={
                "patientId": payment.userId,
                "bookingId": payment.sessionId or payment.id,
                "paymentId": payment.id,
                "amount": refundable,
                "reason": reason,
                "status": "PENDING",
                "source": source,
                "notes": note,
            }
        )
        from app.services.notification import log_admin_notification

        await log_admin_notification(
            db,
            category="refund",
            message=f"Refund case opened for payment {payment.id}: {note or 'booking cancelled'}",
            action_type="refund",
            action_id=refund.id,
        )
    except Exception:
        logger.exception("Could not open a refund case for payment %s", payment.id)
        # Settlement calls this inside its transaction: a failed case must
        # abort the settlement rather than commit money with no way back.
        if strict:
            raise
        return None
    try:
        from app.services.notification_events import notify_refund_opened

        await notify_refund_opened(
            db, refund.id, patient_user_id=payment.userId, amount=refundable
        )
    except Exception:
        logger.exception("Could not tell the patient about refund %s", refund.id)
    return refund
