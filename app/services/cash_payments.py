"""Cash on visit: when the money is actually received.

A cash booking used to be written as a COMPLETED payment the moment it was
made. The patient was told "payment received" for money nobody had collected,
the admin earnings counted it, and cancelling the visit left both in place.

Cash is now PENDING from booking until the visit is marked complete -- the
therapist completing a home visit is the moment the cash changes hands -- and a
cancelled visit cancels whatever was still pending against it. Earnings and the
"payment received" notice both key off COMPLETED, so they follow on their own.
"""

import logging

from prisma import Prisma

from app.services.payments.gateway import CANCELLED, COMPLETED, PENDING

logger = logging.getLogger(__name__)

CASH = "CASH"


def is_cash(method) -> bool:
    return str(method or "").strip().upper() == CASH


async def settle_on_session_status(
    db: Prisma, session_id: str, new_status, *, payer_id: str | None = None
) -> list[str]:
    """Moves a session's pending payments along with the session.

    COMPLETED: pending *cash* payments become COMPLETED (collected at the visit).
    A pending gateway payment is left alone -- only the gateway can say it paid.
    CANCELLED: every pending payment becomes CANCELLED, so an unpaid booking
    that never happened can never be counted.

    Returns the ids of payments that became COMPLETED, for the caller to
    announce. Never raises: a payment bookkeeping hiccup must not undo the
    status change the therapist or patient just made.
    """
    status = str(getattr(new_status, "value", new_status) or "")
    # Only the booking's own payment -- the patient's. Anyone could attach a
    # payment row to a session id, and completing the visit used to settle
    # those too (a forged Rs 999,999 "cash" row became revenue).
    where: dict = {"sessionId": session_id, "status": PENDING}
    if payer_id:
        where["userId"] = payer_id
    try:
        pending = await db.payment.find_many(where=where)
    except Exception:
        logger.exception("Pending payment lookup failed for session %s", session_id)
        return []

    from app.services.payments.state import InvalidTransition, transition_payment

    settled: list[str] = []
    for payment in pending:
        try:
            if status == "COMPLETED" and is_cash(payment.method):
                _, changed = await transition_payment(
                    db, payment, COMPLETED, source="session",
                    detail="cash collected at the visit",
                    data={"transactionRef": "CASH-AT-VISIT", "provider": "manual"},
                )
                if changed:
                    settled.append(payment.id)
            elif status == "CANCELLED":
                await transition_payment(
                    db, payment, CANCELLED, source="session",
                    detail="booking cancelled before payment",
                )
        except InvalidTransition:
            logger.info("Payment %s already moved on; left as it is", payment.id)
        except Exception:
            logger.exception("Could not settle payment %s", payment.id)
    return settled
