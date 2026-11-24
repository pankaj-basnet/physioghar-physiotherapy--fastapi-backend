import logging
import re

from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.media import first_photo_url, thumb_url
from app.clock import is_no_response, nepal_now, slot_is_past
from app.services.photo_policy import is_real_booking, patient_photo_links
from app.services.session_completion import completion_fields
from app.services.clinic_owner import check_booking_type
from app.services.service_area_check import ensure_in_service_area

from datetime import datetime, date, timedelta

logger = logging.getLogger(__name__)


EARLY_START_WINDOW_MINUTES = 10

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
        # Old rows and bare mocks have no flag: that reads as "in the area".
        d["outsideServiceArea"] = bool(d.get("outsideServiceArea", False))
        # Derived for every role from the row's own status and slot (SCRUM-126).
        d["noResponse"] = is_no_response(d)
        # The patient's word on a completed visit (SCRUM-130).
        d.update(completion_fields(d))
        # Filled by the therapist's list (`attach_report_flags`), false elsewhere.
        d["hasNotes"] = False
        d["hasProgressCard"] = False
        # Someone booked for without being saved as a family member reads the
        # same way everywhere a session says who it is for.
        d["familyMemberName"] = (
            member.name if member and member.name else getattr(s, "careRecipientName", None)
        )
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


#: Sessions that occupy a time. A PENDING_HOLD (gateway payment not yet
#: confirmed) never does, so an abandoned payment can be retried at once.
ACTIVE_SLOT_STATUSES = ["SCHEDULED", "IN_PROGRESS"]

#: Raised / returned when the patient already has a visit at that time.
PATIENT_CONFLICT = "PATIENT_CONFLICT"
PATIENT_CONFLICT_MESSAGE = "You already have a visit booked at this time — please choose another."
# create_session refuses a therapist who is not verified (see therapist_access.py).
THERAPIST_NOT_BOOKABLE = "This therapist is not available for booking."
# Every UserStatus except APPROVED.
UNBOOKABLE_STATUSES = ("PENDING", "REJECTED")


async def _active_session_at(
    db: Prisma,
    owner: dict,
    date_obj,
    time_str: str,
    exclude_session_id: str | None = None,
) -> bool:
    """True if an active session matching `owner` (e.g. ``{"therapistId": x}``)
    exists on that day at that time."""
    if isinstance(date_obj, str):
        try:
            date_obj = datetime.fromisoformat(date_obj)
        except ValueError:
            date_obj = datetime.strptime(date_obj, "%Y-%m-%d")
    day_start = date_obj.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = date_obj.replace(hour=23, minute=59, second=59, microsecond=999999)
    where: dict = {
        **owner,
        "date": {"gte": day_start, "lte": day_end},
        "time": time_str,
        "status": {"in": ACTIVE_SLOT_STATUSES},
    }
    if exclude_session_id:
        where["id"] = {"not": exclude_session_id}
    return await db.session.count(where=where) > 0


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
    return await _active_session_at(
        db, {"therapistId": therapist_id}, date_obj, time_str, exclude_session_id
    )


async def is_patient_slot_booked(
    db: Prisma,
    patient_id: str,
    date_obj,
    time_str: str,
    exclude_session_id: str | None = None,
) -> bool:
    """Return True if the patient already has an active session at that
    date/time (with any therapist). Prevents a patient double-booking
    themselves."""
    return await _active_session_at(
        db, {"patientId": patient_id}, date_obj, time_str, exclude_session_id
    )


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


def _starts_within_two_hours(date_value: date | datetime, time_str: str) -> bool:

    session_date = (date_value.date() if isinstance(date_value, datetime) else date_value)

    session_time = datetime.strptime(time_str, "%H:%M").time()
    selected_datetime = datetime.combine(session_date, session_time)

    return selected_datetime < nepal_now() + timedelta(hours=2)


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
    therapist_id = data.get("therapistId")
    if not therapist_id:
        raise ValueError("Invalid therapist selected")

    # A missing or stale therapist ID is a bad foreign-key value and will make
    # Prisma reject the insert with a database-level error. Fail fast here so
    # clients get a clean validation error instead of a 500.
    therapist = await db.therapist.find_unique(
        where={"id": therapist_id}, include={"user": True}
    )
    if therapist is None:
        raise ValueError("Invalid therapist selected")

    # Only a verified therapist can be booked. The listings already hide the
    # others, but a direct call with a pending or rejected therapist's id must
    # not create a session either (SCRUM-136): they cannot accept or run it.
    if getattr(getattr(therapist, "user", None), "status", None) in UNBOOKABLE_STATUSES:
        raise ValueError(THERAPIST_NOT_BOOKABLE)

    # An INFO_ONLY therapist is a directory entry visited at their workplace,
    # with no slots to book. Enforced here rather than only in the UI, so a
    # deep link or a stale client cannot create the session anyway.
    if therapist.listingType == "INFO_ONLY":
        raise ValueError(
            "This therapist is listed for information only and cannot be "
            "booked through the app."
        )

    # A visit of a kind the therapist does not offer (their work mode) is
    # refused, so "patients only see what you turn on" holds for a deep link or a
    # stale client too. Existing therapists default to home visits only.
    check_booking_type(therapist, str(data.get("type") or "HOME_VISIT").upper())

    # A home visit has to be inside the therapist's service area. Checked
    # before the slot and, in the payment route, before any hold or payment
    # row exists, so a refused booking leaves nothing behind.
    # Outside it, the patient may still book (`allowOutsideArea`): the session
    # is then flagged so the therapist can see it and decline.
    outside_area = await ensure_in_service_area(db, therapist, data)

    # The slot list no longer offers a time that has gone, but a stale screen
    # or a direct call can still send one.
    if _starts_in_past(data["date"], data["time"]):
        raise ValueError("That time has already passed — please choose a later one.")

    if data.get("type", "HOME_VISIT") == "HOME_VISIT" and _starts_within_two_hours(
        data["date"], data["time"]):
        raise ValueError(
            "Home visits must be booked at least 2 hours in advance. "
            "Please choose a later time."
        )

    family_member = await validate_family_member(
        db, data.get("patientId"), data.get("familyMemberId")
    )
    if data.get("familyMemberId") and not family_member:
        raise ValueError("Invalid family member")
    if await is_slot_booked(db, data["therapistId"], data["date"], data["time"]):
        raise ValueError("CONFLICT")
    if await is_patient_slot_booked(db, data["patientId"], data["date"], data["time"]):
        raise ValueError(PATIENT_CONFLICT)
    create_data = {
        "therapistId": data["therapistId"],
        "patientId": data["patientId"],
        "date": data["date"],
        "time": data["time"],
        "type": data.get("type", "HOME_VISIT"),
        "address": data["address"],
        "fee": data["fee"],
        "notes": data.get("notes"),
        "healthCondition": data.get("healthCondition"),
    }
    # A clinic visit happens at the clinic, so a pinned home point on one would
    # only send the therapist to the wrong place.
    if create_data["type"] == "HOME_VISIT":
        if data.get("latitude") is not None and data.get("longitude") is not None:
            create_data["latitude"] = data["latitude"]
            create_data["longitude"] = data["longitude"]
        if data.get("landmark"):
            create_data["landmark"] = data["landmark"]
    for field in (
        "prescriptionUrl",
        "prescriptionFileName",
        "careRecipientName",
        "careRecipientPhone",
        "packagePurchaseId",
    ):
        if data.get(field):
            create_data[field] = data[field]
    if outside_area:
        create_data["outsideServiceArea"] = True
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
    if create_data.get("status", "SCHEDULED") == "SCHEDULED":
        # A confirmed booking; an online one waiting for payment (PENDING_HOLD)
        # counts when the payment promotes it.
        from app.services.points import award_referral_for_booking

        await award_referral_for_booking(db, session)
    return _enrich_session(session)


def _date_range(start_date=None, end_date=None) -> dict | None:
    """A ``where["date"]`` filter for an inclusive ``[start_date, end_date]``.

    Slots are naive Nepal dates, so the bounds are plain midnights. The end is
    "before the next midnight" rather than ``<= midnight`` so a row stored
    with a time on it is still inside its own day.
    """
    from datetime import datetime as dt, time as dtime, timedelta

    cond: dict = {}
    if start_date is not None:
        cond["gte"] = dt.combine(start_date, dtime.min)
    if end_date is not None:
        cond["lt"] = dt.combine(end_date + timedelta(days=1), dtime.min)
    return cond or None


async def get_sessions_for_patient(
    db: Prisma, patient_id: str, skip=0, limit=100, start_date=None, end_date=None
):
    where = {"patientId": patient_id, "status": {"not": "PENDING_HOLD"}}
    if cond := _date_range(start_date, end_date):
        where["date"] = cond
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


async def get_sessions_for_therapist(
    db: Prisma, therapist_id: str, skip=0, limit=100, start_date=None, end_date=None
):
    where = {"therapistId": therapist_id, "status": {"not": "PENDING_HOLD"}}
    if cond := _date_range(start_date, end_date):
        where["date"] = cond
    sessions = await db.session.find_many(
        where=where,
        skip=skip,
        take=limit,
        # Date alone left a day's visits in arbitrary order (1 PM above 10 AM).
        order=[{"date": "asc"}, {"time": "asc"}],
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
            "familyMember": True,
        },
    )
    total = await db.session.count(where=where)
    payments = await _payments_for_sessions(db, [s.id for s in sessions])
    return _enrich_sessions(sessions, payments), total


async def get_all_sessions(
    db: Prisma,
    skip=0,
    limit=100,
    start_date=None,
    end_date=None,
    therapist_id=None,
):
    """Every session, for an admin.

    Unfiltered it is the newest bookings first. Asked for one therapist or a
    date range (the Therapist schedules page does), it is that set in visit
    order, like the therapist's own list, so a visit moved to a later day is
    not crowded out by newer bookings of other therapists.
    """
    where = {"status": {"not": "PENDING_HOLD"}}
    if therapist_id:
        where["therapistId"] = therapist_id
    cond = _date_range(start_date, end_date)
    if cond:
        where["date"] = cond
    filtered = bool(therapist_id or cond)
    sessions = await db.session.find_many(
        skip=skip,
        take=limit,
        order=[{"date": "asc"}, {"time": "asc"}] if filtered else {"createdAt": "desc"},
        where=where,
        include={"therapist": True, "familyMember": True},
    )
    total = await db.session.count(where=where)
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
    await db.session.update(
        where={"id": session_id}, 
        data={"status": "CANCELLED"})


# ─── Visit timer: start, end, and the one that is running now ────────────────

#: Statuses that cannot be started, and what to tell the caller. A visit is
#: started exactly once; there is no restart after it ends.
START_BLOCKED = {
    "IN_PROGRESS": "ALREADY_STARTED",
    "COMPLETED": "ALREADY_COMPLETED",
    "CANCELLED": "CANCELLED",
    "PENDING_HOLD": "AWAITING_PAYMENT",
    "RESCHEDULE_REQUESTED": "PENDING_REQUEST",
    "DECLINE_REQUESTED": "PENDING_REQUEST",
}

#: Statuses that cannot be ended, and why. Only a running visit can be ended,
#: so ending is impossible to do twice.
END_BLOCKED = {
    "SCHEDULED": "NOT_STARTED",
    "COMPLETED": "ALREADY_COMPLETED",
    "CANCELLED": "CANCELLED",
    "PENDING_HOLD": "AWAITING_PAYMENT",
    "RESCHEDULE_REQUESTED": "PENDING_REQUEST",
    "DECLINE_REQUESTED": "PENDING_REQUEST",
}

#: The safety net for a therapist who started a visit and forgot to end it.
#: A running visit keeps its slot locked and `IN_PROGRESS` forever otherwise,
#: so it is closed at this many minutes -- enough for any real home visit.
MAX_VISIT_MINUTES = 8 * 60


def _utc_now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _as_utc(moment):
    """A stored instant as an aware UTC one. Prisma hands back naive datetimes
    that are already UTC; comparing those to ``now`` needs the tag put back."""
    from datetime import timezone

    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def _status_of(row) -> str:
    return str(getattr(row, "status", "") or "")


async def _timer_session(db: Prisma, session_id: str):
    """The session, enriched the same way every other read enriches it."""
    row = await db.session.find_unique(
        where={"id": session_id},
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
            "familyMember": True,
        },
    )
    if not row:
        return None
    payments = await _payments_for_sessions(db, [session_id])
    return _enrich_session(row, payments.get(session_id))


async def _planned_minutes(db: Prisma, therapist) -> int:
    """The booked slot length, from the therapist's working hours.

    Only a warning line in the UI: a visit runs as long as it runs.
    """
    from app.services.availability import _get_wh

    fallback = 60
    user_id = getattr(therapist, "userId", None)
    if not user_id:
        return fallback
    try:
        wh = await _get_wh(db, user_id)
    except Exception:
        logger.warning("Could not read working hours for %s", user_id, exc_info=True)
        return fallback
    planned = wh.get("sessionDuration")
    return planned if isinstance(planned, int) and planned > 0 else fallback


async def start_session(
    db: Prisma, session_id: str, *, therapist_id: str | None = None, actor_is_admin: bool = False
):
    """Starts the visit's clock. Returns ``(enriched_session, None)`` or
    ``(None, error_code)``; the caller turns the code into HTTP.

    A compare-and-set on ``status = SCHEDULED`` makes this safe to call twice or
    from two tabs: exactly one caller wins and the other is told it already
    started. There is deliberately no path back to ``SCHEDULED``.
    """
    # from app.clock import nepal_today

    # A visit left running by the old code (no start instant) must not block
    # the new one-at-a-time rule forever; clear it before checking.
    await expire_stale_running_sessions(db)

    session = await db.session.find_unique(
        where={"id": session_id},
        include={"therapist": True, "familyMember": True},
    )
    if not session:
        return None, "NOT_FOUND"

    if not actor_is_admin:
        if therapist_id is None or session.therapistId != therapist_id:
            return None, "FORBIDDEN"

    status = _status_of(session)
    if status in START_BLOCKED:
        return None, START_BLOCKED[status]

    # Times are stored as Asia/Kathmandu wall-clock; "today" means Nepal's today.
    scheduled_date = getattr(session, "date", None)
    scheduled_time = getattr(session, "time", None)

    if scheduled_date is None or not scheduled_time:
        return None, "TOO_EARLY"

    scheduled_day = (
        scheduled_date.date()
        if isinstance(scheduled_date, datetime)
        else scheduled_date
    )

    try:
        hour_text, minute_text = str(scheduled_time).strip().split(":", 2)[:2]
        scheduled_at = datetime(
            scheduled_day.year,
            scheduled_day.month,
            scheduled_day.day,
            int(hour_text),
            int(minute_text),
        )
    except (AttributeError, TypeError, ValueError):
        return None, "TOO_EARLY"

    allowed_start = scheduled_at - timedelta(
        minutes=EARLY_START_WINDOW_MINUTES
    )

    if nepal_now() < allowed_start:
        return None, "TOO_EARLY"

    # One visit at a time, like one ride at a time: starting a second while one
    # is running would leave two timers the therapist cannot account for.
    if not actor_is_admin:
        running = await db.session.find_first(
            where={
                "therapistId": session.therapistId,
                "status": "IN_PROGRESS",
                "id": {"not": session_id},
            }
        )
        if running:
            return None, "ANOTHER_RUNNING"

    planned = await _planned_minutes(db, getattr(session, "therapist", None))
    # Prisma Python's `update_many` returns the affected row count as a plain
    # int (not a BatchPayload), so it is used directly here.
    updated = await db.session.update_many(
        where={"id": session_id, "status": "SCHEDULED"},
        data={
            "status": "IN_PROGRESS",
            "startedAt": _utc_now(),
            "endedAt": None,
            "durationMinutes": None,
            "plannedMinutes": planned,
        },
    )
    if not updated:
        # Someone moved it between the read and the write. Say what it is now.
        fresh = await db.session.find_unique(where={"id": session_id})
        if fresh and _status_of(fresh) == "IN_PROGRESS":
            return None, "ALREADY_STARTED"
        return None, "STATE_CHANGED"

    return await _timer_session(db, session_id), None


async def end_session(
    db: Prisma, session_id: str, *, therapist_id: str | None = None, actor_is_admin: bool = False
):
    """Stops the visit's clock and completes it. ``(session, None)`` or
    ``(None, error_code)``.

    The write is a compare-and-set on ``IN_PROGRESS``, so two therapists'/tabs'
    taps cannot both end it and pay the cash twice. The caller runs the usual
    completion follow-ups (payment settlement, referral award, notifications).
    """
    session = await db.session.find_unique(
        where={"id": session_id},
        include={"therapist": True, "familyMember": True},
    )
    if not session:
        return None, "NOT_FOUND"

    if not actor_is_admin:
        if therapist_id is None or session.therapistId != therapist_id:
            return None, "FORBIDDEN"

    status = _status_of(session)
    if status != "IN_PROGRESS":
        return None, END_BLOCKED.get(status, "NOT_STARTED")

    now = _utc_now()
    started = _as_utc(getattr(session, "startedAt", None))
    data: dict = {"status": "COMPLETED", "endedAt": now}
    if started is not None:
        minutes = int(round((now - started).total_seconds() / 60))
        # A sub-minute tap is still a minute of the therapist's time; a clock
        # that moved backwards must not write a negative length.
        data["durationMinutes"] = max(1, minutes)
    # Rows that started before the timer existed have no start instant. They
    # still end, and their duration stays null rather than invented.

    updated = await db.session.update_many(
        where={"id": session_id, "status": "IN_PROGRESS"}, data=data
    )
    if not updated:
        return None, "ALREADY_COMPLETED"

    return await _timer_session(db, session_id), None


async def reset_session_to_scheduled(
    db: Prisma, session_id: str, *, admin_user_id: str, reason: str | None = None
) -> tuple[object, str | None]:
    """Admin: reopen a visit that was ended by mistake, so the therapist can
    run it again.

    Only a completed visit can be reset -- a visit that is still scheduled or
    running has no need for a clock reset, and the timer rules say a visit is
    started exactly once. Resetting is the deliberate undo of an end: the
    settlement bookkeeping the end wrote is voided (so a later End cannot settle
    the same payment twice) and the referral award the completion paid out is
    taken back, then the timer fields are cleared and the visit returns to
    ``SCHEDULED`` for the therapist's Start button.
    """
    row = await db.session.find_unique(
        where={"id": session_id},
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
            "familyMember": True,
        },
    )
    if not row:
        return None, "NOT_FOUND"
    if _status_of(row) != "COMPLETED":
        return None, "NOT_COMPLETED"

    # Void whatever the completion left pending against this session, so the
    # next End cannot settle the same payment twice.
    try:
        pending_payments = await db.payment.find_many(
            where={"sessionId": session_id, "status": "PENDING"}
        )
        from app.services.payments.state import transition_payment

        for payment in pending_payments:
            try:
                await transition_payment(
                    db, payment, "CANCELLED", source="admin",
                    actor_id=admin_user_id, detail="visit reset",
                )
            except Exception:
                logger.warning("Reset: could not void payment %s", payment.id, exc_info=True)
    except Exception:
        logger.warning("Reset: payment lookup failed", exc_info=True)

    # Take back the referral award the completion paid out.
    try:
        from app.services.points import reverse_for_session

        await reverse_for_session(db, session_id, reason or "Session reset by admin")
    except Exception:
        logger.warning("Reset: referral reversal failed", exc_info=True)

    try:
        from app.services.therapist_credits import reverse_therapist_session_credits

        await reverse_therapist_session_credits(db, session_id)
    except Exception:
        logger.warning("Reset: therapist credit reversal failed", exc_info=True)

    # Drop the completion / rating notifications so a reopened visit is not
    # still telling the patient to rate a visit that never counted.
    try:
        from app.services.user_notification import delete_session_notifications

        await delete_session_notifications(db, session_id)
    except Exception:
        logger.warning("Reset: notification cleanup failed", exc_info=True)

    try:
        from app.services.activity_log import log_admin_activity

        await log_admin_activity(
            db,
            admin_user_id,
            "SESSION_RESET",
            "Session",
            session_id,
            {"reason": reason} if reason else None,
        )
    except Exception:
        logger.warning("Reset: activity log failed", exc_info=True)

    data = {
        "status": "SCHEDULED",
        "startedAt": None,
        "endedAt": None,
        "durationMinutes": None,
        "plannedMinutes": None,
        # The reopened visit did not count, so neither does what the patient
        # said about it; the next completion asks again (SCRUM-130).
        "patientConfirmedAt": None,
        "completionDisputedAt": None,
    }
    updated = await db.session.update(
        where={"id": session_id},
        data=data,
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
        },
    )
    payments = await _payments_for_sessions(db, [session_id])
    return _enrich_session(updated, payments.get(session_id)), None


async def get_active_session(db: Prisma, therapist_id: str):
    """The visit this therapist is running right now, or None.

    Sweeps a forgotten visit first, so opening the timer never shows a visit
    that has been running since yesterday.
    """
    await expire_stale_running_sessions(db)
    session = await db.session.find_first(
        where={"therapistId": therapist_id, "status": "IN_PROGRESS"},
        include={
            "therapist": True,
            "patient": {"include": {"patientProfile": True}},
            "familyMember": True,
        },
        order={"startedAt": "desc"},
    )
    if not session:
        return None
    payments = await _payments_for_sessions(db, [session.id])
    return _enrich_session(session, payments.get(session.id))


async def expire_stale_running_sessions(db: Prisma, max_minutes: int = MAX_VISIT_MINUTES) -> int:
    """Closes visits left running past ``max_minutes``.

    A forgotten End is the one failure this feature can create on its own: an
    ``IN_PROGRESS`` session holds its slot and never leaves the therapist's
    schedule. Rather than a scheduler the project does not have, this runs
    opportunistically wherever the timer is read (active session, start), the
    same way `expire_stale_pending_holds` runs on booking.

    The length written is the cap, not the wall-clock time since the tap: a
    visit abandoned overnight must not read as a 14-hour session.

    Rows from before the timer have no ``startedAt`` at all, so a cutoff on it
    would never match them -- and an old ``IN_PROGRESS`` row would otherwise
    block its therapist's "one visit at a time" rule forever. They are closed
    without a length (there is no start to measure from) rather than invented.
    """
    from datetime import timedelta

    now = _utc_now()
    cutoff = now - timedelta(minutes=max_minutes)
    try:
        stale = await db.session.find_many(
            where={
                "status": "IN_PROGRESS",
                "OR": [
                    {"startedAt": {"lt": cutoff}},
                    {"startedAt": None},
                ],
            }
        )
        if not stale:
            return 0
        for row in stale:
            started = _as_utc(getattr(row, "startedAt", None))
            if started is None:
                # Legacy row: no clock ever ran, so close it and leave the
                # length empty instead of making one up.
                data = {"status": "COMPLETED", "endedAt": now}
            else:
                data = {
                    "status": "COMPLETED",
                    "startedAt": started,
                    "endedAt": started + timedelta(minutes=max_minutes),
                    "durationMinutes": max_minutes,
                }
            await db.session.update_many(
                where={"id": row.id, "status": "IN_PROGRESS"}, data=data
            )
        from app.services.session_lifecycle import after_status_change

        for row in stale:
            # A visit closed by the sweep is still a completed visit: it
            # releases referral points exactly as one ended by the therapist.
            await after_status_change(db, row.id, "COMPLETED")
        logger.warning(
            "Closed %s session(s) left running for more than %s minutes",
            len(stale),
            max_minutes,
        )
        return len(stale)
    except Exception:
        # Housekeeping must never break the screen that triggered it.
        logger.warning("Could not sweep stale running sessions", exc_info=True)
        return 0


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
    if await is_patient_slot_booked(
        db, session.patientId, new_date, new_time, exclude_session_id=session.id
    ):
        return PATIENT_CONFLICT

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


#: A patient can't move a visit that starts in less than this many hours: the
#: therapist may already be on the way. Only the patient's own reschedule is
#: held to it; admin approving a therapist's request (``_validate_slot_change``)
#: is not.
RESCHEDULE_CUTOFF_HOURS = 2
RESCHEDULE_TOO_LATE = "RESCHEDULE_TOO_LATE"
RESCHEDULE_TOO_LATE_MESSAGE = (
    f"You cannot reschedule an appointment within {RESCHEDULE_CUTOFF_HOURS} hours "
    "of its scheduled time. Please contact support for assistance."
)


#: A visit the therapist never answered is a support case, not a self-service
#: one: the patient can no longer cancel or move it (SCRUM-126).
NO_RESPONSE = "NO_RESPONSE"
NO_RESPONSE_MESSAGE = (
    "This appointment has passed with no response from your therapist, so it "
    "cannot be cancelled. Please contact support."
)


def _inside_reschedule_cutoff(session) -> bool:
    """Whether the session's *current* slot starts in under the cutoff, or has
    started. Slots are Nepal wall-clock, so compare with Nepal's now."""
    from datetime import datetime as dt, timedelta

    try:
        hours, minutes = (int(part) for part in str(session.time).split(":")[:2])
        d = session.date
        start = dt(d.year, d.month, d.day, hours, minutes)
    except (ValueError, AttributeError, TypeError):
        return False  # an unreadable slot is not a reason to block the patient
    return start - nepal_now() < timedelta(hours=RESCHEDULE_CUTOFF_HOURS)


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
    if is_no_response(session):
        return None, NO_RESPONSE
    if _inside_reschedule_cutoff(session):
        return None, RESCHEDULE_TOO_LATE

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

#: The admin typed a date or time the slot checks cannot read.
INVALID_SLOT = "INVALID_SLOT"


def _is_slot_text(date_str: str, time_str: str) -> bool:
    """Whether ``date_str`` is ``YYYY-MM-DD`` and ``time_str`` is ``HH:MM``."""
    from datetime import datetime as dt

    try:
        dt.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    except ValueError:
        return False
    return True


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else ""


def _request_reason(notes: str | None) -> str:
    """The therapist's note is stored as ``"{reason}|..."``; take just the text."""
    if not notes:
        return ""
    return notes.split("|")[0].strip()


_PROPOSAL = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?")


def _request_proposal(notes: str | None) -> tuple[str, str]:
    """The slot after the ``|`` (``"{reason}|YYYY-MM-DD HH:MM"``), if the therapist proposed one."""
    if not notes or "|" not in notes:
        return "", ""
    match = _PROPOSAL.fullmatch(notes.split("|", 1)[1].strip())
    if not match:
        return "", ""
    return match.group(1), match.group(2) or ""


async def list_pending_requests(
    db: Prisma, request_type: str | None = None
) -> list[dict]:
    """Every session a therapist has asked admin to reschedule or decline.

    ``request_type`` narrows the list to one of ``PENDING_REQUEST_STATUSES``.
    """
    statuses = [request_type] if request_type else list(PENDING_REQUEST_STATUSES)
    sessions = await db.session.find_many(
        where={"status": {"in": statuses}},
        order=[{"date": "asc"}, {"time": "asc"}],
        include={"therapist": True, "patient": True},
    )
    items = []
    for s in sessions:
        therapist = getattr(s, "therapist", None)
        patient = getattr(s, "patient", None)
        proposed_date, proposed_time = _request_proposal(getattr(s, "notes", None))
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
                "proposedDate": proposed_date,
                "proposedTime": proposed_time,
                "requestedAt": _iso(getattr(s, "updatedAt", None)),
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
        if not _is_slot_text(new_date, new_time):
            return None, INVALID_SLOT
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
    if data["status"] == "CANCELLED":
        # An approved decline ends the visit like any other cancellation: the
        # payment, points and any refund owed have to follow it.
        from app.services.session_lifecycle import after_status_change

        await after_status_change(db, session_id, "CANCELLED")
    return _enrich_session(updated), None
