import logging

from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.media import first_photo_url, thumb_url
from app.clock import slot_is_past
from app.services.photo_policy import is_real_booking, patient_photo_links

logger = logging.getLogger(__name__)


def _enrich_session(s, payment=None):
    if s is None:
        return {"id": "", "therapistName": "", "patientName": "", "patientPhone": ""}
    try:
        d = s.model_dump() if hasattr(s, "model_dump") else vars(s)
        d["therapistName"] = ""
        d["paymentMethod"] = getattr(payment, "method", "") or "" if payment else ""
        d["paymentStatus"] = getattr(payment, "status", "") or "" if payment else ""
        if hasattr(s, "therapist") and s.therapist:
            d["therapistName"] = s.therapist.name if s.therapist.name else ""
            d["therapistSpecialty"] = getattr(s.therapist, "specialty", "") or ""
            d["therapistLicenseNumber"] = getattr(s.therapist, "licenseNumber", "") or ""
            media = getattr(s.therapist, "mediaUrls", None)
            photo = first_photo_url(media) if isinstance(media, str) else None
            d["therapistPhoto"] = photo
            d["therapistPhotoThumb"] = thumb_url(photo)
        patient = getattr(s, "patient", None)
        d["patientName"] = patient.name if patient and patient.name else ""
        d["patientPhone"] = patient.phone if patient and patient.phone else ""
        # Needs the patient's profile loaded (`patient.patientProfile`); only the
        # therapist-facing queries do that, so a patient's own list stays null.
        profile = getattr(patient, "patientProfile", None) if patient else None
        photo = getattr(profile, "photo", None) if profile else None
        d["patientPhoto"], d["patientPhotoThumb"] = patient_photo_links(
            photo, d.get("status")
        )
        # The pinned point follows the same rule as the patient's photo: only
        # while the session is a real booking. The typed address stays, as it
        # always has; the point is the more precise of the two.
        if not is_real_booking(d.get("status")):
            d["latitude"] = None
            d["longitude"] = None
        member = getattr(s, "familyMember", None)
        d["familyMemberId"] = getattr(s, "familyMemberId", None)
        d["familyMemberName"] = member.name if member and member.name else None
        return d
    except Exception:
        return {"id": getattr(s, "id", ""), "therapistName": "", "patientName": "", "patientPhone": ""}


def _enrich_sessions(sessions: list, payment_map: dict | None = None):
    payment_map = payment_map or {}
    return [
        _enrich_session(s, payment_map.get(getattr(s, "id", None)))
        for s in sessions
    ]


async def _payments_for_sessions(db: Prisma, session_ids: list) -> dict:
    """Map sessionId -> the Payment that tells its story, for a batch of
    sessions. A settled (COMPLETED) payment wins; otherwise the newest. Empty
    when nothing was ever paid, so the session reads as method-less."""
    ids = [sid for sid in session_ids if sid]
    if not ids:
        return {}
    payments = await db.payment.find_many(
        where={"sessionId": {"in": ids}}, order={"createdAt": "asc"}
    )
    by_session: dict = {}
    for p in payments:
        sid = getattr(p, "sessionId", None)
        if not sid:
            continue
        current = by_session.get(sid)
        if current is None or str(getattr(p, "status", "") or "") == "COMPLETED":
            by_session[sid] = p
    return by_session


async def validate_family_member(db: Prisma, user_id: str, family_member_id: str | None):
    """Validate that a family member belongs to the given patient. Returns the member or None."""
    if not family_member_id:
        return None
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    if not profile:
        return None
    member = await db.familymember.find_unique(where={"id": family_member_id})
    if not member or member.patientId != profile.id:
        return None
    return member


async def is_slot_booked(
    db: Prisma,
    therapist_id: str,
    date_obj,
    time_str: str,
    exclude_session_id: str | None = None,
) -> bool:
    """Return True if the therapist/date/time slot is already occupied by an
    active (scheduled or in-progress) session. Used to prevent two patients
    booking the same time slot of the same therapist."""
    from datetime import datetime as dt

    if isinstance(date_obj, str):
        try:
            date_obj = dt.fromisoformat(date_obj)
        except ValueError:
            date_obj = dt.strptime(date_obj, "%Y-%m-%d")
    day_start = date_obj.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = date_obj.replace(hour=23, minute=59, second=59, microsecond=999999)
    where: dict = {
        "therapistId": therapist_id,
        "date": {"gte": day_start, "lte": day_end},
        "time": time_str,
        "status": {"in": ["SCHEDULED", "IN_PROGRESS"]},
    }
    if exclude_session_id:
        where["id"] = {"not": exclude_session_id}
    existing = await db.session.count(where=where)
    return existing > 0


async def expire_stale_pending_holds(db: Prisma, hold_minutes: int = 20):
    """Cancel sessions created as PENDING_HOLD that were never upgraded to
    SCHEDULED by a confirmed payment. They never lock the slot, but sweeping
    them keeps the bookkeeping honest for the patient's own session list.

    Best effort, and deliberately so. This runs opportunistically at the top of
    the booking handler, where it is housekeeping and not part of what the
    patient asked for -- so a failure here must never cost them the booking.

    That is not hypothetical: a client generated before the PENDING_HOLD
    migration rejects the enum value, this sweep raises, and every booking
    returns 500 "A database error occurred" while the actual booking code is
    fine. Whoever deploys still has to run `prisma generate`; this makes the
    failure loud in the log and harmless to the caller.
    """
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=hold_minutes)
    try:
        stale = await db.session.find_many(
            where={"status": "PENDING_HOLD", "createdAt": {"lt": cutoff}}
        )
        await db.session.update_many(
            where={"status": "PENDING_HOLD", "createdAt": {"lt": cutoff}},
            data={"status": "CANCELLED"},
        )
        # Their pending payments and any points spent go with them.
        from app.services.session_lifecycle import after_status_change

        for held in stale or []:
            await after_status_change(db, held.id, "CANCELLED")
    except Exception as e:
        logger.warning(
            "Could not sweep expired PENDING_HOLD sessions: %s: %s",
            type(e).__name__,
            e,
        )


def _starts_in_past(date_value, time_str: str) -> bool:
    from datetime import datetime as dt

    if isinstance(date_value, str):
        date_key = date_value[:10]
    elif isinstance(date_value, dt):
        date_key = date_value.strftime("%Y-%m-%d")
    else:
        return False
    return slot_is_past(date_key, time_str)


async def create_session(db: Prisma, data: dict):
    # An INFO_ONLY therapist is a directory entry visited at their workplace,
    # with no slots to book. Enforced here rather than only in the UI, so a
    # deep link or a stale client cannot create the session anyway.
    therapist = await db.therapist.find_unique(
        where={"id": data["therapistId"]}
    )
    if therapist and therapist.listingType == "INFO_ONLY":
        raise ValueError(
            "This therapist is listed for information only and cannot be "
            "booked through the app."
        )

    # The slot list no longer offers a time that has gone, but a stale screen
    # or a direct call can still send one.
    if _starts_in_past(data["date"], data["time"]):
        raise ValueError("That time has already passed — please choose a later one.")

    family_member = await validate_family_member(
        db, data.get("patientId"), data.get("familyMemberId")
    )
    if data.get("familyMemberId") and not family_member:
        raise ValueError("Invalid family member")
    if await is_slot_booked(db, data["therapistId"], data["date"], data["time"]):
        raise ValueError("CONFLICT")
    create_data = {
        "therapistId": data["therapistId"],
        "patientId": data["patientId"],
        "date": data["date"],
        "time": data["time"],
        "type": data.get("type", "HOME_VISIT"),
        "address": data["address"],
        "fee": data["fee"],
        "notes": data.get("notes"),
    }
    # A clinic visit happens at the clinic, so a pinned home point on one would
    # only send the therapist to the wrong place.
    if create_data["type"] == "HOME_VISIT":
        if data.get("latitude") is not None and data.get("longitude") is not None:
            create_data["latitude"] = data["latitude"]
            create_data["longitude"] = data["longitude"]
        if data.get("landmark"):
            create_data["landmark"] = data["landmark"]
    if data.get("status"):
        create_data["status"] = data["status"]
    if family_member:
        create_data["familyMemberId"] = family_member.id
    if data.get("clinicId"):
        create_data["clinicId"] = data["clinicId"]
    try:
        session = await db.session.create(
            data=create_data, include={"therapist": True, "familyMember": True}
        )
    except UniqueViolationError:
        # `Session_therapistId_date_time_active_key` is partial: it covers only
        # SCHEDULED and IN_PROGRESS, matching `is_slot_booked` above. Landing
        # here means somebody took the slot between that check and this insert,
        # which is exactly the race the index exists to lose safely.
        #
        # The guard is also the backstop for the index itself. It used to be a
        # plain unique over every status, so a single CANCELLED row made its
        # slot unbookable forever and the caller got a 500. If that shape ever
        # comes back — a `db push` against an older schema, a reverted
        # migration — this at least reports it as a conflict instead.
        raise ValueError("CONFLICT")
    return _enrich_session(session)


async def get_sessions_for_patient(db: Prisma, patient_id: str, skip=0, limit=100):
    where = {"patientId": patient_id, "status": {"not": "PENDING_HOLD"}}
    sessions = await db.session.find_many(
        where=where,
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
        include={"therapist": True, "familyMember": True},
    )
    total = await db.session.count(where=where)
    payments = await _payments_for_sessions(db, [s.id for s in sessions])
    return _enrich_sessions(sessions, payments), total


async def get_sessions_for_therapist(db: Prisma, therapist_id: str, skip=0, limit=100):
    where = {"therapistId": therapist_id, "status": {"not": "PENDING_HOLD"}}
    sessions = await db.session.find_many(
        where=where,
        skip=skip,
        take=limit,
        order={"date": "asc"},
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
            "familyMember": True,
        },
    )
    total = await db.session.count(where=where)
    payments = await _payments_for_sessions(db, [s.id for s in sessions])
    return _enrich_sessions(sessions, payments), total


async def get_all_sessions(db: Prisma, skip=0, limit=100):
    sessions = await db.session.find_many(
        skip=skip, take=limit, order={"createdAt": "desc"},
        where={"status": {"not": "PENDING_HOLD"}},
        include={"therapist": True, "familyMember": True},
    )
    total = await db.session.count(where={"status": {"not": "PENDING_HOLD"}})
    payments = await _payments_for_sessions(db, [s.id for s in sessions])
    return _enrich_sessions(sessions, payments), total


async def get_session(db: Prisma, session_id: str):
    session = await db.session.find_unique(where={"id": session_id}, include={"therapist": True, "familyMember": True})
    if not session:
        return None
    payments = await _payments_for_sessions(db, [session_id])
    return _enrich_session(session, payments.get(session_id))


async def update_session(db: Prisma, session_id: str, data: dict):
    session = await db.session.update(
        where={"id": session_id},
        data=data,
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
            "familyMember": True,
        },
    )
    return _enrich_session(session)


async def delete_session(db: Prisma, session_id: str):
    await db.session.delete(where={"id": session_id})


async def _validate_slot_change(db: Prisma, session, new_date: str, new_time: str):
    """Shared slot checks for any move of an existing session.

    Returns an error string (``"CONFLICT"`` for a taken slot) or ``None`` when
    the slot is usable. Used by both the patient's self-service reschedule and
    the admin's approval of a therapist's reschedule request.
    """
    from datetime import datetime as dt

    old_date_str = session.date.strftime("%Y-%m-%d")
    if old_date_str == new_date and session.time == new_time:
        return "New slot must be different from the current one"
    if slot_is_past(new_date, new_time):
        return "That time has already passed — please choose a later one."

    conflict = await db.session.find_first(
        where={
            "therapistId": session.therapistId,
            "date": dt.strptime(new_date, "%Y-%m-%d"),
            "time": new_time,
            "status": {"in": ["SCHEDULED", "IN_PROGRESS"]},
            "id": {"not": session.id},
        }
    )
    if conflict:
        return "CONFLICT"

    therapist = getattr(session, "therapist", None)
    therapist_user_id = (
        therapist.userId
        if therapist and hasattr(therapist, "userId")
        else session.therapistId
    )
    from app.services.availability import _generate_slots, _get_wh

    wh = await _get_wh(db, therapist_user_id)
    step = wh.get("sessionDuration", 60) + wh.get("breakDuration", 0)
    valid_times = set(
        _generate_slots(wh["start"], wh["end"], step, wh.get("sessionDuration", 60))
    )
    if new_time not in valid_times:
        return "Invalid time slot for this therapist"
    return None


async def reschedule_session(
    db: Prisma, session_id: str, patient_id: str, new_date: str, new_time: str
):
    session = await db.session.find_unique(
        where={"id": session_id}, include={"therapist": True, "familyMember": True}
    )
    if not session:
        return None, "Session not found"
    if session.patientId != patient_id:
        return None, "Not authorized"
    if session.status != "SCHEDULED":
        return None, "Only scheduled sessions can be rescheduled"

    error = await _validate_slot_change(db, session, new_date, new_time)
    if error:
        return None, error

    from datetime import datetime as dt

    updated = await db.session.update(
        where={"id": session_id},
        data={"date": dt.strptime(new_date, "%Y-%m-%d"), "time": new_time},
        include={"therapist": True, "patient": True, "familyMember": True},
    )
    return _enrich_session(updated), None


PENDING_REQUEST_STATUSES = ("RESCHEDULE_REQUESTED", "DECLINE_REQUESTED")


def _request_reason(notes: str | None) -> str:
    """The therapist's note is stored as ``"{reason}|..."``; take just the text."""
    if not notes:
        return ""
    return notes.split("|")[0].strip()


async def list_pending_requests(db: Prisma) -> list[dict]:
    """Every session a therapist has asked admin to reschedule or decline."""
    sessions = await db.session.find_many(
        where={"status": {"in": list(PENDING_REQUEST_STATUSES)}},
        order=[{"date": "asc"}, {"time": "asc"}],
        include={"therapist": True, "patient": True},
    )
    items = []
    for s in sessions:
        therapist = getattr(s, "therapist", None)
        patient = getattr(s, "patient", None)
        items.append(
            {
                "id": s.id,
                "patient": (getattr(patient, "name", None) or "") or "Patient",
                "patientId": s.patientId,
                "patientPhone": getattr(patient, "phone", None) or "",
                "therapist": (getattr(therapist, "name", None) or "") or "Therapist",
                "therapistId": s.therapistId,
                "date": s.date.strftime("%Y-%m-%d") if s.date else "",
                "time": s.time or "",
                "sessionType": s.type or "",
                "address": getattr(s, "address", None) or "",
                "fee": getattr(s, "fee", 0) or 0,
                "requestType": s.status,
                "reason": _request_reason(getattr(s, "notes", None)),
            }
        )
    return items


async def resolve_session_request(
    db: Prisma,
    session_id: str,
    action: str,
    new_date: str | None = None,
    new_time: str | None = None,
):
    """Approve or decline a therapist's reschedule/decline request.

    * reschedule + approve -> move the visit to ``new_date``/``new_time``, confirm it
    * reschedule + decline -> keep the original time, confirm it
    * decline    + approve -> cancel the visit
    * decline    + decline -> keep the visit confirmed

    Returns ``(enriched_session, None)`` or ``(None, error)``.
    """
    from datetime import datetime as dt

    session = await db.session.find_unique(
        where={"id": session_id},
        include={"therapist": True, "patient": True, "familyMember": True},
    )
    if not session:
        return None, "NOT_FOUND"

    request_type = session.status
    if request_type not in PENDING_REQUEST_STATUSES:
        return None, "NO_REQUEST"

    if action == "approve" and request_type == "DECLINE_REQUESTED":
        data = {"status": "CANCELLED"}
    elif action == "approve":
        # reschedule: a concrete new slot is required.
        if not new_date or not new_time:
            return None, "MISSING_SLOT"
        error = await _validate_slot_change(db, session, new_date, new_time)
        if error:
            return None, error
        data = {
            "status": "SCHEDULED",
            "date": dt.strptime(new_date, "%Y-%m-%d"),
            "time": new_time,
        }
    else:
        # Declining either request simply keeps the visit confirmed.
        data = {"status": "SCHEDULED"}

    updated = await db.session.update(
        where={"id": session_id},
        data=data,
        include={"therapist": True, "patient": True, "familyMember": True},
    )
    return _enrich_session(updated), None
