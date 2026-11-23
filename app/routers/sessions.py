from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    reverse_for_session,
    notify_payment_received,
    notify_session_booked,
    notify_session_cancelled,
    notify_session_rescheduled,
    notify_session_started,
    notify_session_status_change,
    PaginationParams,
    RescheduleRequest,
    SessionCreate,
    SessionListResponse,
    SessionResponse,
    SessionUpdate,
    attach_review_state,
    create_session,
    delete_session,
    end_session,
    get_active_session,
    get_all_sessions,
    get_current_user,
    get_db,
    get_or_404,
    get_session,
    get_sessions_for_patient,
    get_sessions_for_therapist,
    get_therapist_by_user,
    pagination_params,
    reschedule_session,
    start_session,
    update_session,
)

from app.clock import is_no_response, nepal_now
from app.models.session import DisputeCompletionRequest, DisputeCompletionResponse
from app.routers.consent import require_booking_consent
from app.services.notification_events import notify_session_confirmed
from app.services.patient import missing_booking_fields, profile_incomplete_detail
from app.services.report import attach_report_flags
from app.services.service_area_check import ServiceAreaError, outside_area_detail
from app.services.session import (
    NO_RESPONSE,
    NO_RESPONSE_MESSAGE,
    PATIENT_CONFLICT,
    PATIENT_CONFLICT_MESSAGE,
    RESCHEDULE_TOO_LATE,
    RESCHEDULE_TOO_LATE_MESSAGE,
)
from app.services import session_completion
from app.services.session_lifecycle import after_status_change, record_who_cancelled

#: What a patient may set on their own session: call it off, or ask the
#: therapist to move or cancel it. Marking it under way or complete is the
#: therapist's word -- a patient setting COMPLETED used to mark their own
#: unpaid cash as received.
async def _therapist_price(db: Prisma, therapist_id: str, fallback: float) -> float:
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    price = getattr(therapist, "price", None) if therapist else None
    return float(price) if isinstance(price, (int, float)) and price > 0 else float(fallback)


PATIENT_SETTABLE = {"CANCELLED", "RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"}
# Only admin moves a visit out of these.
FINAL_STATUSES = {"COMPLETED", "CANCELLED"}


def _status_text(value) -> str:
    return str(getattr(value, "value", value) or "")


def _field(row, name, default=None):
    """A field from an enriched session dict or a Prisma row."""
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


async def _run_status_follow_ups(
    db: Prisma,
    session_id: str,
    updated,
    *,
    new_status: str | None,
    previous_status: str,
    actor_user_id: str | None,
    actor_role=None,
    background_tasks: BackgroundTasks,
) -> None:
    """Everything that must follow a status write, wherever it came from.

    ``PUT /sessions/{id}`` and ``POST /sessions/{id}/end`` both land here, so a
    visit ended through the timer settles its cash, pays the referral, and
    notifies the patient exactly as a status edit always did. Nothing happens
    unless the status actually moved.
    """
    if not new_status:
        return
    new_status = _status_text(new_status).upper()
    previous = _status_text(previous_status)
    if new_status == previous:
        # A re-save is not a transition: no feed entry, no second payout.
        return

    from app.services.notification import log_admin_notification

    # `update_session`/`_timer_session` already return the enriched row
    # (relations included), so its names are the reliable ones. `session` from
    # `get_or_404` has no `patient`/`therapist` loaded, so enriching it yielded
    # "" for both and every admin feed message read "Unknown's session".
    patient_name = _field(updated, "patientName") or "Unknown"
    therapist_name = _field(updated, "therapistName") or "Unknown"
    if new_status == "CANCELLED":
        await log_admin_notification(
            db,
            category="booking",
            message=f"Booking cancelled — {patient_name} with {therapist_name}",
            action_type="booking",
            action_id=session_id,
        )
    elif new_status == "RESCHEDULE_REQUESTED":
        await log_admin_notification(
            db,
            category="reschedule",
            message=f"Reschedule requested for {patient_name}'s session with {therapist_name}",
            action_type="booking",
            action_id=session_id,
        )

    background_tasks.add_task(
        notify_session_status_change,
        db,
        session_id,
        new_status=new_status,
        previous_status=previous,
        actor_user_id=actor_user_id,
    )

    # Cash collected at the visit, or an unpaid booking that will never be
    # paid: the session's pending payments follow its status.
    if new_status in ("COMPLETED", "CANCELLED") and previous != new_status:
        if new_status == "CANCELLED" and actor_role is not None:
            await record_who_cancelled(db, session_id, actor_role)
        for payment_id in await after_status_change(db, session_id, new_status):
            background_tasks.add_task(notify_payment_received, db, payment_id)

    # Referral points held on the booking are released by after_status_change
    # above when the visit completes.
    if new_status == "CANCELLED" and previous == "COMPLETED":
        # A completed session that is later cancelled or refunded takes its
        # award with it.
        await reverse_for_session(db, session_id, "Session cancelled after completion")


def _check_status_change(role, session, new_status) -> None:
    if not new_status:
        return
    new = _status_text(new_status).upper()
    current = _status_text(getattr(session, "status", ""))
    if role == Role.ADMIN:
        return
    # A finished visit stays finished. Cancelling a completed one used to work
    # for the patient as well as the therapist: the therapist lost the earning,
    # the patient got their points back, and the cash already handed over
    # stayed "received". Undoing either outcome is a support case, for admin.
    if current in FINAL_STATUSES and new != current:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This visit is already completed."
                if current == "COMPLETED"
                else "This visit is already cancelled."
            )
            + " Please contact support to change it.",
        )
    # A hold becomes a booking only by being paid for (confirm_payment).
    if current == "PENDING_HOLD" and new != "CANCELLED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking is waiting for its payment.",
        )
    # A visit that is running can only be stopped through the timer. A generic
    # status write that cancelled it would leave `startedAt` set with no end and
    # drop the visit out of the therapist's timer mid-appointment.
    if current == "IN_PROGRESS" and new != current:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This visit is in progress. End it before cancelling or changing it.",
        )
    # The visit's clock is the therapist's word, and only the timer routes may
    # write it. A generic PUT would complete a visit that was never started and
    # leave `startedAt`/`durationMinutes` empty.
    if role == Role.THERAPIST and new != current and new in (
        "IN_PROGRESS",
        "COMPLETED",
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Use Start session to begin a visit and End session to finish it."
            ),
        )
    if role == Role.PATIENT and new not in PATIENT_SETTABLE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only your therapist can change a visit to that status.",
        )
    # The patient's cancel (the app cancels with this PUT) and their requests to
    # move or drop a visit all go to a therapist who never answered this one;
    # it is support's to settle (SCRUM-126). Therapist and admin are not held.
    if role == Role.PATIENT and new != current and is_no_response(session):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=NO_RESPONSE_MESSAGE,
        )
    if new == "COMPLETED":
        d = getattr(session, "date", None)
        if d is not None:
            today = nepal_now().date()
            if (d.year, d.month, d.day) > (today.year, today.month, today.day):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A visit can be marked complete on or after its day.",
                )

router = APIRouter(prefix="/sessions", tags=["Sessions"])


async def _response(db: Prisma, user, session: dict) -> SessionResponse:
    """One session as its caller sees it: a patient's carries its review state.

    Every route that answers with a single session goes through here, so the
    state a client caches from a write is the same as the one it reads back.
    """
    if user.role == Role.PATIENT:
        await attach_review_state(db, [session])
    return SessionResponse.model_validate(session)


# ─── Visit timer ──────────────────────────────────────────────────────────────

#: Chosen error code -> (HTTP status, what the therapist reads).
START_ERRORS = {
    "NOT_FOUND": (status.HTTP_404_NOT_FOUND, "Session not found."),
    "FORBIDDEN": (
        status.HTTP_403_FORBIDDEN,
        "Only the therapist assigned to this visit can start it.",
    ),
    "ALREADY_STARTED": (
        status.HTTP_409_CONFLICT,
        "This visit has already been started. A visit can only be started once.",
    ),
    "ALREADY_COMPLETED": (
        status.HTTP_409_CONFLICT,
        "This visit is already completed.",
    ),
    "CANCELLED": (status.HTTP_409_CONFLICT, "This visit was cancelled."),
    "AWAITING_PAYMENT": (
        status.HTTP_409_CONFLICT,
        "This booking is waiting for its payment.",
    ),
    "PENDING_REQUEST": (
        status.HTTP_409_CONFLICT,
        "This visit has a reschedule or cancellation request waiting on admin.",
    ),
    "TOO_EARLY": (
        status.HTTP_400_BAD_REQUEST,
        "This visit is scheduled for a later day. You can start it on that day.",
    ),
    "ANOTHER_RUNNING": (
        status.HTTP_409_CONFLICT,
        "You already have a visit in progress. End it before starting another.",
    ),
    "STATE_CHANGED": (
        status.HTTP_409_CONFLICT,
        "This visit changed while you were starting it. Refresh and try again.",
    ),
}

END_ERRORS = {
    "NOT_FOUND": (status.HTTP_404_NOT_FOUND, "Session not found."),
    "FORBIDDEN": (
        status.HTTP_403_FORBIDDEN,
        "Only the therapist assigned to this visit can end it.",
    ),
    "NOT_STARTED": (
        status.HTTP_409_CONFLICT,
        "Start this visit before ending it.",
    ),
    "ALREADY_COMPLETED": (
        status.HTTP_409_CONFLICT,
        "This visit has already ended.",
    ),
    "CANCELLED": (status.HTTP_409_CONFLICT, "This visit was cancelled."),
    "AWAITING_PAYMENT": (
        status.HTTP_409_CONFLICT,
        "This booking is waiting for its payment.",
    ),
    "PENDING_REQUEST": (
        status.HTTP_409_CONFLICT,
        "This visit has a reschedule or cancellation request waiting on admin.",
    ),
}


async def _timer_scope(db: Prisma, current_user):
    """``(therapist_id, is_admin)`` for a timer call.

    An admin may end (or start) any visit as a support action; a therapist may
    only touch their own. Anyone else is refused here, before the service.
    """
    if current_user.role == Role.ADMIN:
        return None, True
    if current_user.role != Role.THERAPIST:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a therapist can run a visit's timer.",
        )
    therapist = await get_therapist_by_user(db, current_user.id)
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return therapist.id, False


def _raise_timer_error(code: str, table: dict) -> None:
    http_status, detail = table.get(
        code, (status.HTTP_400_BAD_REQUEST, "The visit could not be updated.")
    )
    raise HTTPException(status_code=http_status, detail=detail)


@router.post(
    "", response_model=SessionResponse, status_code=status.HTTP_201_CREATED
)
async def book_session(
    data: SessionCreate,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    missing = await missing_booking_fields(db, current_user)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=profile_incomplete_detail(missing),
        )
    await require_booking_consent(db, current_user, data.familyMemberId)
    try:
        session = await create_session(
            db,
            {
                "therapistId": data.therapistId,
                "patientId": current_user.id,
                "date": data.date,
                "time": data.time,
                "type": data.type.upper(),
                "address": data.address,
                "latitude": data.latitude,
                "longitude": data.longitude,
                "landmark": data.landmark,
                "allowOutsideArea": data.allowOutsideArea,
                # The therapist's price, not the client's figure: payouts and
                # earnings sum Session.fee, and "fee": 0 used to be accepted.
                "fee": await _therapist_price(db, data.therapistId, data.fee),
                "familyMemberId": data.familyMemberId,
                "notes": data.notes,
                "healthCondition": data.healthCondition,
            },
        )
    except ServiceAreaError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=outside_area_detail(),
        )
    except ValueError as e:
        if str(e) == "CONFLICT":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="That time slot was just booked — please choose another.",
            )
        if str(e) == PATIENT_CONFLICT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=PATIENT_CONFLICT_MESSAGE
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # Off the response path: the patient gets their booking back even if the
    # feed write fails.
    background_tasks.add_task(notify_session_booked, db, session["id"])
    return await _response(db, current_user, session)


@router.patch("/{session_id}/reschedule", response_model=SessionResponse)
async def reschedule_session_by_id(
    session_id: str,
    data: RescheduleRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma =Depends(get_db),
):
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    updated, error = await reschedule_session(
        db, session_id, current_user.id, data.newDate, data.newTime
    )
    if error == "CONFLICT":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That slot was just booked — please choose another.",
        )
    if error == PATIENT_CONFLICT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=PATIENT_CONFLICT_MESSAGE
        )
    if error == NO_RESPONSE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=NO_RESPONSE_MESSAGE,
        )
    if error == RESCHEDULE_TOO_LATE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=RESCHEDULE_TOO_LATE_MESSAGE,
        )
    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=error
        )
    background_tasks.add_task(notify_session_rescheduled, db, session_id)
    return await _response(db, current_user, updated)


@router.get("", response_model=SessionListResponse)
async def list_sessions(
    pagination: PaginationParams = Depends(pagination_params),
    start_date: date | None = Query(
        None, alias="startDate", description="First visit day to include (YYYY-MM-DD)."
    ),
    end_date: date | None = Query(
        None, alias="endDate", description="Last visit day to include (YYYY-MM-DD)."
    ),
    therapist_id: str | None = Query(
        None,
        alias="therapistId",
        description="Admin only: one therapist's sessions. Ignored for other roles.",
    ),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The caller's sessions, oldest visit first for therapists.

    ``startDate`` / ``endDate`` are optional and inclusive. Without them the
    list is capped by ``limit`` and, ordered oldest first, a therapist with
    more than ``limit`` sessions stops seeing new ones, so clients that show
    upcoming visits should pass ``startDate``. An admin can narrow the list
    with the range and ``therapistId`` too; unfiltered it is the newest
    bookings first.
    """
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="startDate must not be after endDate",
        )
    range_kwargs = {"start_date": start_date, "end_date": end_date}
    if current_user.role == Role.PATIENT:
        sessions, total = await get_sessions_for_patient(
            db, current_user.id, **pagination, **range_kwargs
        )
        await attach_review_state(db, sessions)
    elif current_user.role == Role.THERAPIST:
        therapist = await get_therapist_by_user(db, current_user.id)
        if not therapist:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        sessions, total = await get_sessions_for_therapist(
            db, therapist.id, **pagination, **range_kwargs
        )
        await attach_report_flags(db, sessions)
    elif current_user.role == Role.ADMIN:
        sessions, total = await get_all_sessions(
            db, **pagination, **range_kwargs, therapist_id=therapist_id
        )
    else:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    return SessionListResponse(
        sessions=[SessionResponse.model_validate(s) for s in sessions],
        total=total,
    )


@router.get("/active", response_model=SessionResponse | None)
async def get_running_session(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The visit this therapist is running right now, or ``null``.

    Declared before ``GET /{session_id}`` on purpose: FastAPI matches routes in
    declaration order, and a later ``/active`` would be read as a session id.
    """
    if current_user.role != Role.THERAPIST:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a therapist has a running visit.",
        )
    therapist = await get_therapist_by_user(db, current_user.id)
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    session = await get_active_session(db, therapist.id)
    return SessionResponse.model_validate(session) if session else None


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session_by_id(
    session_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    session = await get_session(db, session_id)
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # Only the patient, their therapist, or an admin. Any signed-in user could
    # read any session -- address, notes, pinned point -- by its id.
    if current_user.role != Role.ADMIN and session.get("patientId") != current_user.id:
        therapist = await get_therapist_by_user(db, current_user.id)
        if not therapist or session.get("therapistId") != therapist.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return await _response(db, current_user, session)


@router.put("/{session_id}", response_model=SessionResponse)
async def update_session_by_id(
    session_id: str,
    data: SessionUpdate,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    session = await get_or_404(db, "session", session_id)
    if current_user.role == Role.ADMIN:
        pass
    elif current_user.role == Role.THERAPIST:
        therapist = await get_therapist_by_user(db, current_user.id)
        if not therapist or session.therapistId != therapist.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    elif session.patientId != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    payload = data.model_dump(exclude_none=True)
    _check_status_change(current_user.role, session, payload.get("status"))
    if "date" in payload or "time" in payload:
        # Moving a visit has its own route with its own checks (free slot,
        # working hours, not in the past). Here it skipped all of them.
        if current_user.role != Role.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Use the reschedule request to change a visit's time.",
            )
    previous_status = session.status
    updated = await update_session(db, session_id, payload)

    await _run_status_follow_ups(
        db,
        session_id,
        updated,
        new_status=payload.get("status"),
        previous_status=previous_status,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        background_tasks=background_tasks,
    )

    return await _response(db, current_user, updated)


@router.post("/{session_id}/start", response_model=SessionResponse)
async def start_session_by_id(
    session_id: str,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Starts the visit's clock. One visit, one start -- there is no restart."""
    therapist_id, is_admin = await _timer_scope(db, current_user)
    session, error = await start_session(
        db, session_id, therapist_id=therapist_id, actor_is_admin=is_admin
    )
    if error:
        _raise_timer_error(error, START_ERRORS)

    # Off the response path: the therapist's clock must not wait on a feed
    # write, and a failed notification never un-starts the visit.
    background_tasks.add_task(notify_session_started, db, session_id)
    return await _response(db, current_user, session)


@router.post("/{session_id}/end", response_model=SessionResponse)
async def end_session_by_id(
    session_id: str,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Ends the running visit, records its length, and completes it.

    Completion is the moment cash changes hands, the referral pays out, and the
    patient is told the visit is done -- so it runs the same follow-ups as a
    status write, through `_run_status_follow_ups`.
    """
    therapist_id, is_admin = await _timer_scope(db, current_user)
    session, error = await end_session(
        db, session_id, therapist_id=therapist_id, actor_is_admin=is_admin
    )
    if error:
        _raise_timer_error(error, END_ERRORS)

    await _run_status_follow_ups(
        db,
        session_id,
        session,
        new_status="COMPLETED",
        previous_status="IN_PROGRESS",
        actor_user_id=current_user.id,
        background_tasks=background_tasks,
    )
    return await _response(db, current_user, session)


# ─── The patient's word on a completed visit (SCRUM-130) ─────────────────────

COMPLETION_ERRORS = {
    session_completion.NOT_FOUND: (status.HTTP_404_NOT_FOUND, "Session not found."),
    session_completion.NOT_COMPLETED: (
        status.HTTP_409_CONFLICT,
        session_completion.NOT_COMPLETED_MESSAGE,
    ),
    session_completion.DISPUTED: (
        status.HTTP_409_CONFLICT,
        session_completion.DISPUTED_MESSAGE,
    ),
    session_completion.ALREADY_CONFIRMED: (
        status.HTTP_409_CONFLICT,
        session_completion.ALREADY_CONFIRMED_MESSAGE,
    ),
}


def _require_patient(current_user, action: str) -> None:
    if current_user.role != Role.PATIENT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Only the patient can {action} a visit.",
        )


@router.post("/{session_id}/confirm-completion", response_model=SessionResponse)
async def confirm_session_completion(
    session_id: str,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """One tap: the patient says the completed visit really happened.

    Releases the therapist's earnings for it at once instead of after the hold,
    and tells the therapist. Idempotent: confirming again keeps the first time
    and answers 200 without telling the therapist twice.
    """
    _require_patient(current_user, "confirm")
    session, error, changed = await session_completion.confirm_completion(
        db, session_id, current_user.id
    )
    if error:
        _raise_timer_error(error, COMPLETION_ERRORS)
    if changed:
        background_tasks.add_task(notify_session_confirmed, db, session_id)
    return await _response(db, current_user, session)


@router.post(
    "/{session_id}/dispute-completion", response_model=DisputeCompletionResponse
)
async def dispute_session_completion(
    session_id: str,
    data: DisputeCompletionRequest | None = None,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The patient reports that the completed visit did not happen as recorded.

    Files a complaint for support and keeps the therapist's earnings for the
    visit on hold until an admin resolves it.
    """
    _require_patient(current_user, "report a problem with")
    session, complaint_id, error = await session_completion.dispute_completion(
        db, session_id, current_user.id, data.description if data else None
    )
    if error:
        _raise_timer_error(error, COMPLETION_ERRORS)
    return DisputeCompletionResponse(
        session=await _response(db, current_user, session), complaintId=complaint_id
    )


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_session(
    session_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    session = await get_or_404(db, "session", session_id)
    if (
        session.patientId != current_user.id
        and current_user.role != Role.ADMIN
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    # Awaited rather than backgrounded, unlike every other producer here: this
    # endpoint hard-deletes the row, and a background task would run after it
    # is gone with no names or times left to write. `safe_notify` swallows, so
    # an inline call still cannot fail the delete.
    if current_user.role != Role.ADMIN and _status_text(session.status) == "COMPLETED":
        # A completed visit is a record (and may carry a review); deleting it
        # used to take the review with it and leave the rating stale.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A completed visit cannot be deleted.",
        )
    if current_user.role == Role.PATIENT and is_no_response(session):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=NO_RESPONSE_MESSAGE,
        )
    await notify_session_cancelled(db, session_id, actor_user_id=current_user.id)
    # The payment and any points spent go with it -- the row is about to be
    # removed, and nothing would ever settle them afterwards.
    if _status_text(session.status) != "CANCELLED":
        await record_who_cancelled(db, session_id, current_user.role)
    await after_status_change(db, session_id, "CANCELLED")
    had_review = await db.review.find_unique(where={"sessionId": session_id})
    await delete_session(db, session_id)
    if had_review:
        from app.services.review import recompute_therapist_rating

        await recompute_therapist_rating(db, session.therapistId)
