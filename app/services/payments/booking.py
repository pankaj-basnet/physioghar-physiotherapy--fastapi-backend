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


async def promote_hold_after_payment(db: Prisma, payment, notify: Notify | None = None):
    """Lift a PENDING_HOLD session to SCHEDULED once its payment is confirmed.

    Returns "CONFLICT" if another patient took the slot while the hold was
    open (the hold is cancelled and an admin refund is flagged); "COMPLETED"
    when the booking is promoted; None if there is nothing pending.
    """
    from app.services.notification import log_admin_notification
    from app.services.session import get_session, is_slot_booked, update_session
    from app.services.session_lifecycle import after_status_change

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
        await open_refund_case(db, payment, note="Paid after the booking had ended")
        return "REFUND_REQUIRED"
    if await is_slot_booked(
        db,
        held["therapistId"],
        held["date"],
        held["time"],
        exclude_session_id=held["id"],
    ):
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
        return "CONFLICT"
    await update_session(db, held["id"], {"status": "SCHEDULED"})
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

    if not payment.sessionId:
        return
    held = await get_session(db, payment.sessionId)
    if not held or held.get("status") != "PENDING_HOLD":
        return
    await update_session(db, held["id"], {"status": "CANCELLED"})
    await after_status_change(db, held["id"], "CANCELLED")


async def open_refund_case(db: Prisma, payment, *, note: str | None = None):
    """Open a PENDING refund case for captured money whose booking is gone.

    Idempotent: one open case per payment. The case only *asks* for a refund;
    an admin still approves it and the provider still has to execute it
    (refunds.py). Never raises.
    """
    from app.services.payments.money import to_decimal

    try:
        existing = await db.refund.find_first(
            where={"paymentId": payment.id, "status": {"not": "DENIED"}}
        )
        if existing:
            return existing
        refundable = to_decimal(payment.amount) - to_decimal(
            getattr(payment, "amountRefunded", 0) or 0
        )
        if refundable <= 0:
            return None
        refund = await db.refund.create(
            data={
                "patientId": payment.userId,
                "bookingId": payment.sessionId or payment.id,
                "paymentId": payment.id,
                "amount": refundable,
                "reason": "CANCELLATION",
                "status": "PENDING",
                "source": "SYSTEM",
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
        return refund
    except Exception:
        logger.exception("Could not open a refund case for payment %s", payment.id)
        return None
