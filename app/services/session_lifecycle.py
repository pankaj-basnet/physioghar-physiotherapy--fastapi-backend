"""What has to follow a session's status, wherever the change is made.

A session is cancelled from several places -- the patient, the therapist, an
admin, a gateway that failed, the sweep of abandoned holds, a hard delete --
and each used to do its own subset of the follow-up. A cancelled visit left
its payment PENDING forever on some paths, and points spent on it were simply
lost on all of them. Everything that must happen when a session ends goes
through here.
"""

import logging

from prisma import Prisma

from app.services.cash_payments import settle_on_session_status

logger = logging.getLogger(__name__)


async def refund_redeemed_points(db: Prisma, session_id: str) -> int:
    """Gives back points spent on a booking that will not happen.

    Idempotent: the refund carries its own key, so a second cancellation (or a
    retry) cannot pay the points back twice. Returns the points refunded.
    """
    from app.services.points import grant

    try:
        spent = await db.pointtransaction.find_many(
            where={"refType": "SESSION", "refId": session_id, "type": "REDEMPTION"}
        )
    except Exception:
        logger.exception("Could not look up points spent on session %s", session_id)
        return 0
    refunded = 0
    for row in spent:
        points = -int(row.delta)
        if points <= 0:
            continue
        created = await grant(
            db,
            row.userId,
            delta=points,
            type="ADJUSTMENT",
            status="AVAILABLE",
            reason="Points returned: the booking was cancelled",
            ref_type="SESSION",
            ref_id=session_id,
            idempotency_key="redeem-refund:{}".format(row.id),
        )
        if created is not None:
            refunded += points
    return refunded


async def after_status_change(db: Prisma, session_id: str, new_status) -> list[str]:
    """Moves the session's own payments along and, on cancellation, returns
    the points spent on it. Returns ids of payments that became COMPLETED.

    Never raises: the status change itself has already happened.
    """
    status = str(getattr(new_status, "value", new_status) or "")
    if status not in ("COMPLETED", "CANCELLED"):
        return []
    try:
        session = await db.session.find_unique(where={"id": session_id})
    except Exception:
        logger.exception("Session lookup failed for %s", session_id)
        session = None
    patient_id = getattr(session, "patientId", None) if session else None
    settled = await settle_on_session_status(
        db, session_id, status, payer_id=patient_id
    )
    if status == "COMPLETED" and session is not None:
        try:
            from app.services.therapist_credits import (
                award_monthly_session_goal,
                award_session_credit,
            )
            await award_session_credit(db, session)
            await award_monthly_session_goal(db, session)
        except Exception:
            logger.exception(
                "Could not award therapist credits for session %s",
                session_id,
            )

        try:
            from app.services.points import announce_awards, award_referral_for_session

            await announce_awards(db, await award_referral_for_session(db, session))
        except Exception:
            logger.exception("Referral release failed for session %s", session_id)
        from app.services.rewards import award_milestone

        await award_milestone(db, session.patientId)
        if getattr(session, "packagePurchaseId", None):
            from app.services.package_purchase import on_visit_completed

            settled = [*settled, *await on_visit_completed(db, session)]
    if status == "CANCELLED":

        try:
            from app.services.therapist_credits import reverse_therapist_session_credits

            await reverse_therapist_session_credits(db, session_id)
        except Exception:
            logger.exception(
                "Could not reverse therapist credits for session %s",
                session_id,
            )

        
        from app.services.points import reverse_booking_award

        # A booking that never happened takes back the referral points held
        # on it (moved to the patient's next booking, if any).
        await reverse_booking_award(db, session_id)
        try:
            await refund_redeemed_points(db, session_id)
        except Exception:
            logger.exception("Could not refund points for session %s", session_id)
        try:
            from app.services.rewards import release_vouchers

            await release_vouchers(db, "SESSION", session_id)
        except Exception:
            logger.exception("Could not release the voucher for session %s", session_id)
        await open_refund_cases_for_paid_session(db, session_id, patient_id)
    return settled


async def open_refund_cases_for_paid_session(
    db: Prisma, session_id: str, patient_id: str | None
) -> None:
    """A booking that was already paid for is cancelled (or deleted): the
    money is captured and nothing would ever return it. Open a refund case
    per captured payment for an admin to decide on. Uncollected cash is still
    PENDING and is simply cancelled; cash marked COMPLETED was really received,
    so it is owed back like any other payment. A patient cancelling inside the
    late cutoff is owed only the set share of the session fee. Never raises.
    """
    from app.services.payments.booking import open_refund_case
    from app.services.refund_policy import (
        get_refund_policy,
        is_late_patient_cancellation,
        late_cancellation_amount,
    )

    where: dict = {
        "sessionId": session_id,
        "status": {"in": ["COMPLETED", "PARTIALLY_REFUNDED"]},
    }
    if patient_id:
        where["userId"] = patient_id
    try:
        paid = await db.payment.find_many(where=where)
    except Exception:
        logger.exception("Paid payment lookup failed for session %s", session_id)
        return
    if not paid:
        return

    policy = await get_refund_policy(db)
    try:
        session = await db.session.find_unique(where={"id": session_id})
        late = session is not None and is_late_patient_cancellation(session, policy)
    except Exception:
        # Not knowing it was late must never cost the patient their money.
        logger.exception("Could not tell whether session %s was cancelled late", session_id)
        late = False

    for payment in paid:
        if late:
            await open_refund_case(
                db,
                payment,
                note=f"Late cancellation: {policy['lateCancelRefundPercent']}% of the session fee",
                amount=late_cancellation_amount(payment, policy),
            )
        else:
            await open_refund_case(db, payment, note="Paid booking was cancelled")


async def record_who_cancelled(db: Prisma, session_id: str, role) -> None:
    """Who called a visit off, which decides how much of it is refunded. Must
    run before the follow-ups read it. Never raises: not knowing means a full
    refund, which is the safe side to be wrong on."""
    from datetime import datetime, timezone

    try:
        await db.session.update(
            where={"id": session_id},
            data={
                "cancelledBy": str(getattr(role, "value", role)),
                "cancelledAt": datetime.now(timezone.utc),
            },
        )
    except Exception:
        logger.exception("Could not record who cancelled session %s", session_id)
