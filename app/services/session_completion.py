"""The patient's word on a completed visit (SCRUM-130).

A therapist ends a visit and the platform marks it ``COMPLETED``; this module
is the patient's check on that. One tap confirms the visit happened, or reports
that it did not. The two answers live in two nullable columns of `Session`:

* ``patientConfirmedAt``: confirmed (by the patient, or by an admin for them).
  The therapist's earnings for the visit are released at once.
* ``completionDisputedAt``: the patient reported a problem. A complaint is
  filed for an admin, and the earnings stay on hold until one resolves it.

Neither column is ever cleared by a request, so a dispute an admin later
overrides with a confirmation stays on the record. Both are null on every row
from before this shipped, which reads as "no answer": such a visit is released
after the hold exactly as it always was (`earnings_balance.py`).

Nothing here raises for an expected refusal: the functions return an error code
and the router turns it into HTTP.
"""

import logging
from datetime import datetime, timezone

from prisma import Prisma

logger = logging.getLogger(__name__)

NOT_COMPLETED = "NOT_COMPLETED"
NOT_FOUND = "NOT_FOUND"
DISPUTED = "DISPUTED"
ALREADY_CONFIRMED = "ALREADY_CONFIRMED"

NOT_COMPLETED_MESSAGE = "Only a completed visit can be confirmed."
DISPUTED_MESSAGE = "A problem was already reported for this visit."
ALREADY_CONFIRMED_MESSAGE = "This visit was already confirmed."

#: The complaint's category for a disputed visit. Also how a repeated dispute
#: finds the complaint it already filed instead of filing another.
DISPUTE_CATEGORY = "Session not completed"
DISPUTE_DEFAULT_DESCRIPTION = (
    "The patient reported that this visit did not happen as recorded."
)


def _get(row, name):
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _stamp(row, name) -> datetime | None:
    """A stored instant, or None. Anything that is not a datetime (a bare mock
    attribute, say) reads as unset, so old rows and test doubles stay false."""
    value = _get(row, name)
    return value if isinstance(value, datetime) else None


def _status(row) -> str:
    status = _get(row, "status")
    return str(getattr(status, "value", status) or "")


def completion_fields(row) -> dict:
    """The three derived fields every session payload carries.

    ``awaitingConfirmation`` is what a client keys its "Did your visit
    happen?" card on: completed, and the patient has not answered either way.
    """
    confirmed_at = _stamp(row, "patientConfirmedAt")
    disputed = _stamp(row, "completionDisputedAt") is not None
    return {
        "patientConfirmedAt": confirmed_at,
        "completionDisputed": disputed,
        "awaitingConfirmation": (
            _status(row) == "COMPLETED" and confirmed_at is None and not disputed
        ),
    }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _owned_session(db: Prisma, session_id: str, patient_id: str):
    """The patient's own session with both parties loaded, or None.

    A session booked for a family member or a care recipient carries the
    booker's id as ``patientId``, so owning the booking is owning the visit.
    Someone else's session reads as missing rather than forbidden.
    """
    row = await db.session.find_unique(
        where={"id": session_id},
        include={"therapist": True, "patient": True},
    )
    if row is None or _get(row, "patientId") != patient_id:
        return None
    return row


async def confirm_completion(db: Prisma, session_id: str, patient_id: str):
    """The patient confirms a completed visit.

    Returns ``(session, error, changed)``. ``changed`` is True only for the call
    that actually wrote the confirmation, so the caller notifies the therapist
    once however many times the button is tapped. Confirming again keeps the
    first time and succeeds.
    """
    from app.services.session import _timer_session

    row = await _owned_session(db, session_id, patient_id)
    if row is None:
        return None, NOT_FOUND, False
    if _status(row) != "COMPLETED":
        return None, NOT_COMPLETED, False
    changed = False
    if _stamp(row, "patientConfirmedAt") is None:
        if _stamp(row, "completionDisputedAt") is not None:
            return None, DISPUTED, False
        # Compare-and-set, so a dispute filed between the read and the write
        # still wins and two taps cannot both count as the first one.
        changed = bool(
            await db.session.update_many(
                where={
                    "id": session_id,
                    "status": "COMPLETED",
                    "patientConfirmedAt": None,
                    "completionDisputedAt": None,
                },
                data={"patientConfirmedAt": _utc_now()},
            )
        )
        if not changed:
            fresh = await db.session.find_unique(where={"id": session_id})
            if fresh is not None and _stamp(fresh, "patientConfirmedAt") is None:
                return None, DISPUTED, False
    return await _timer_session(db, session_id), None, changed


async def _file_dispute_complaint(db: Prisma, row, description: str | None) -> str | None:
    """The complaint for a disputed visit: the existing one, or a new one.

    Returns its id, or None when it could not be filed -- the dispute itself is
    already recorded and an admin can see it on the booking, so a complaint
    failure must not undo it. Asking again files it then.
    """
    from app.services.complaint import create_complaint
    from app.services.notification import log_admin_notification

    patient = _get(row, "patient")
    therapist = _get(row, "therapist")
    patient_id = _get(row, "patientId")
    session_id = _get(row, "id")
    try:
        existing = await db.complaint.find_first(
            where={
                "complainantId": patient_id,
                "bookingId": session_id,
                "category": DISPUTE_CATEGORY,
            }
        )
        if existing is not None:
            return _get(existing, "id")
        patient_name = _get(patient, "name") or "Patient"
        therapist_name = _get(therapist, "name") or "Therapist"
        complaint = await create_complaint(
            db,
            {
                # Who filed it, as the web's patient complaint form sends it.
                "type": "patient",
                "complainantId": patient_id,
                "complainantName": patient_name,
                # A complaint names the person, not the profile row.
                "againstId": _get(therapist, "userId") or _get(row, "therapistId"),
                "againstName": therapist_name,
                "category": DISPUTE_CATEGORY,
                "priority": "Normal",
                "description": (description or "").strip() or DISPUTE_DEFAULT_DESCRIPTION,
                "bookingId": session_id,
            },
        )
        await log_admin_notification(
            db,
            category="complaint",
            message=(
                f"{patient_name} says the visit with {therapist_name} "
                "did not happen as recorded"
            ),
            action_type="complaint",
            action_id=_get(complaint, "id"),
        )
        return _get(complaint, "id")
    except Exception:
        logger.exception("Could not file the complaint for session %s", session_id)
        return None


async def dispute_completion(
    db: Prisma, session_id: str, patient_id: str, description: str | None
):
    """The patient reports that a completed visit did not happen as recorded.

    Returns ``(session, complaint_id, error)``. Disputing again is allowed and
    files nothing new: the first time is kept and the first complaint returned.
    """
    from app.services.session import _timer_session

    row = await _owned_session(db, session_id, patient_id)
    if row is None:
        return None, None, NOT_FOUND
    if _status(row) != "COMPLETED":
        return None, None, NOT_COMPLETED
    if _stamp(row, "patientConfirmedAt") is not None:
        return None, None, ALREADY_CONFIRMED
    if _stamp(row, "completionDisputedAt") is None:
        updated = await db.session.update_many(
            where={
                "id": session_id,
                "status": "COMPLETED",
                "patientConfirmedAt": None,
                "completionDisputedAt": None,
            },
            data={"completionDisputedAt": _utc_now()},
        )
        if not updated:
            fresh = await db.session.find_unique(where={"id": session_id})
            if fresh is not None and _stamp(fresh, "patientConfirmedAt") is not None:
                return None, None, ALREADY_CONFIRMED
    complaint_id = await _file_dispute_complaint(db, row, description)
    return await _timer_session(db, session_id), complaint_id, None


async def admin_set_completion(
    db: Prisma, session_id: str, confirmed: bool, admin_user_id: str
):
    """Admin settles a disputed (or unanswered) visit: ``(session, error)``.

    ``confirmed=True`` stamps the confirmation if there is none; the dispute is
    left as history. ``confirmed=False`` changes nothing: it is the admin saying
    the dispute stands, and a visit is never un-confirmed.
    """
    from app.services.activity_log import log_admin_activity
    from app.services.session import _timer_session

    row = await db.session.find_unique(where={"id": session_id})
    if row is None:
        return None, NOT_FOUND
    if _status(row) != "COMPLETED":
        return None, NOT_COMPLETED
    if confirmed and _stamp(row, "patientConfirmedAt") is None:
        await db.session.update_many(
            where={"id": session_id, "patientConfirmedAt": None},
            data={"patientConfirmedAt": _utc_now()},
        )
        try:
            await log_admin_activity(
                db, admin_user_id, "SESSION_COMPLETION_CONFIRMED", "Session", session_id
            )
        except Exception:
            logger.warning("Admin confirm: activity log failed", exc_info=True)
    return await _timer_session(db, session_id), None
