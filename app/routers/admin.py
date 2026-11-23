from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from prisma import Prisma
from prisma.enums import UserStatus

from app import (
    PaginationParams,
    UserResponse,
    get_admin_user,
    get_current_user,
    get_db,
    get_or_404,
    notify_application_decided,
    notify_refund_decided,
    notify_refund_opened,
    notify_request_resolved,
    pagination_params,
    settings,
)
from app.services.notification_events import notify_document_decided
from app.services.email.notifications import (
    send_account_verified_email,
    send_application_rejected_email,
)
from app.services.auth import set_temporary_password
from app.models.admin import (
    AdminBookingData,
    AdminBookingListResponse,
    AdminCompletionUpdate,
    AdminCreateTherapistRequest,
    AdminDashboardStats,
    AdminEarningsResponse,
    AdminEarningsTrendResponse,
    AdminPatientData,
    AdminPatientListResponse,
    AdminPatientUpdate,
    AdminPerformanceData,
    AdminPerformanceListResponse,
    AdminPerformanceUpdate,
    AdminRecentActivity,
    AdminRejectRequest,
    AdminRescheduleRequestData,
    AdminRescheduleRequestListResponse,
    AdminResolveRescheduleRequest,
    AdminRunningVisitData,
    AdminRunningVisitListResponse,
    AdminSessionResetRequest,
    AdminTherapistCreatedResponse,
    AdminTherapistData,
    AdminTherapistListResponse,
    AdminTherapistUpdate,
    RemoveFromTeamRequest,
    ResolveRequest,
    ScheduleReviewRequest,
    AdminReportData,
    AdminReportListResponse,
)
from app.models.complaint import (
    ComplaintCreate,
    ComplaintListResponse,
    ComplaintResponse,
    ComplaintUpdate,
)
from app.models.service_area import (
    ServiceAreaCreate,
    ServiceAreaListResponse,
    ServiceAreaResponse,
    ServiceAreaUpdate,
    TherapistAssignRequest,
)
from app.services.admin import (
    approve_admin_therapist,
    create_therapist_by_admin,
    delete_admin_performance,
    delete_admin_patient,
    delete_admin_therapist,
    get_admin_bookings,
    get_admin_dashboard_stats,
    get_admin_earnings,
    get_admin_earnings_trend,
    get_admin_patient,
    get_admin_patients,
    get_admin_performance,
    get_admin_performance_detail,
    get_admin_recent_activity,
    get_admin_running_visits,
    get_admin_therapist,
    get_admin_therapists,
    reject_admin_therapist,
    remove_from_team,
    resolve_therapist_user,
    resolve_therapist,
    schedule_review,
    update_admin_performance,
    update_admin_patient,
    update_admin_therapist,
)
from app.services.session import reset_session_to_scheduled
from app.services import session_completion
from app.services.complaint import (
    assign_complaint,
    create_complaint,
    delete_complaint,
    get_complaint,
    get_complaints,
    update_complaint,
)
from app.services.service_area import (
    assign_therapist_to_area,
    create_service_area,
    delete_service_area,
    get_service_area,
    get_service_areas,
    update_service_area,
)
from app.models.session import SessionResponse
from app.services.notification_events import (
    notify_refund_completed,
    notify_refund_delayed,
    notify_refund_details_needed,
)
from app.services.payments.refunds import (
    RefundError,
    claim_payout,
    execute_refund,
    has_destination,
    mark_refund_completed,
    mark_refund_failed,
    release_payout,
)
from app.services.payments.state import status_of
from app.models.refund import (
    AssignRequest,
    ManualCaseCreate,
    ManualCaseResponse,
    PayoutDetails,
    RefundCreate,
    RefundListResponse,
    RefundResponse,
    RefundStatsResponse,
    RefundUpdate,
    RefundCompleteRequest,
    RefundExecutionResponse,
    RefundFailRequest,
    RefundTransactionResponse,
)
from app.services.refund import (
    STATUS_MAP,
    assign_refund,
    create_manual_case,
    create_refund,
    delete_refund,
    get_refund,
    get_refund_stats,
    get_refunds,
    set_payout_details,
    update_refund,
)
from app.services.activity_log import log_admin_activity, get_activity_logs
from app.services.rate_change import price_change_metadata
from app.services.session import (
    INVALID_SLOT,
    PATIENT_CONFLICT,
    PATIENT_CONFLICT_MESSAGE,
    list_pending_requests,
    resolve_session_request,
)
from app.models.verification import (
    VerificationCreate,
    VerificationListResponse,
    VerificationResponse,
    VerificationUpdate,
)
from app.services.verification import (
    create_verification,
    delete_verification,
    get_verification,
    get_verifications,
    update_verification,
)

router = APIRouter(prefix="/admin", tags=["Admin"])


@router.get("/users", response_model=list[UserResponse])
async def list_users(
    role: str | None = None,
    pagination: PaginationParams = Depends(pagination_params),
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    where = {}
    if role:
        where["role"] = role.upper()
    users = await db.user.find_many(
        where=where, order={"createdAt": "desc"}, skip=pagination["skip"], take=pagination["limit"]
    )
    return [UserResponse.model_validate(u) for u in users]


@router.put("/users/{user_id}/status", response_model=UserResponse)
async def update_user_status(
    user_id: str,
    new_status: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "user", user_id)
    updated = await db.user.update(
        where={"id": user_id},
        data={"status": getattr(UserStatus, new_status.upper(), UserStatus.APPROVED)},
    )
    from app.services.points import (
        award_referral_for_verified_therapist,
        reverse_referral_for_referee,
    )

    if str(getattr(updated.status, "value", updated.status)) == "APPROVED":
        await award_referral_for_verified_therapist(db, user_id)
    else:
        await reverse_referral_for_referee(db, user_id, "Referred account suspended")
    await log_admin_activity(
        db, _.id, "TOGGLE_USER_STATUS", "User", user_id,
        {"name": updated.name, "status": updated.status},
    )
    return UserResponse.model_validate(updated)


@router.get("/therapists", response_model=AdminTherapistListResponse)
async def list_therapists_admin(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    specialty: str | None = None,
    status: str | None = None,
    city: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "asc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_admin_therapists(
        db,
        skip=skip,
        limit=limit,
        search=search,
        specialty=specialty,
        status=status,
        city=city,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return AdminTherapistListResponse(items=items, total=total)


@router.get("/therapists/pending", response_model=list[UserResponse])
async def list_pending_therapists(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    users = await db.user.find_many(
        where={"role": "THERAPIST", "status": "PENDING"},
        order={"createdAt": "desc"},
    )
    return [UserResponse.model_validate(u) for u in users]


@router.post("/therapists", response_model=AdminTherapistCreatedResponse, status_code=status.HTTP_201_CREATED)
async def create_therapist_by_admin_endpoint(
    data: AdminCreateTherapistRequest,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing_user = await db.user.find_unique(where={"email": data.email})
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists",
        )
    result = await create_therapist_by_admin(db, data.model_dump())
    await log_admin_activity(
        db, _.id, "CREATE_THERAPIST", "Therapist",
        result.get("id") or "",
        {"name": result.get("name")},
    )
    return AdminTherapistCreatedResponse(**result)


@router.get("/therapists/{therapist_id}", response_model=AdminTherapistData)
async def get_therapist_admin(
    therapist_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await get_admin_therapist(db, therapist_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.put("/therapists/{therapist_id}", response_model=AdminTherapistData)
async def update_therapist_admin(
    therapist_id: str,
    data: AdminTherapistUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    payload = data.model_dump(exclude_none=True)
    current, _user = await resolve_therapist_user(db, therapist_id)
    price_change = price_change_metadata(current, payload.get("price")) if current else {}
    try:
        result = await update_admin_therapist(db, therapist_id, payload)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await log_admin_activity(
        db, _.id, "UPDATE_THERAPIST", "Therapist", therapist_id,
        {"name": result.get("name"), **price_change},
    )
    return result


@router.put("/therapists/{therapist_id}/approve", response_model=AdminTherapistData)
async def approve_therapist_admin(
    therapist_id: str,
    background_tasks: BackgroundTasks,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await approve_admin_therapist(db, therapist_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await log_admin_activity(
        db, _.id, "APPROVE_THERAPIST", "Therapist", therapist_id,
        {"name": result.get("name")},
    )
    from app.services.notification import log_admin_notification
    await log_admin_notification(
        db,
        category="verification",
        message=f"Therapist **{result.get('name', 'Unknown')}** has been verified and approved",
        action_type="therapist",
        action_id=therapist_id,
    )
    therapist_row, user = await resolve_therapist_user(db, therapist_id)
    if user and user.status == "APPROVED":
        temp_password = None
        if getattr(user, "mustChangePassword", False):
            temp_password = await set_temporary_password(db, user.id)
        background_tasks.add_task(
            send_account_verified_email,
            user.email,
            user.name,
            temp_password,
            user.email,
        )
        # The in-app twin of that email. The producer dedupes on the therapist
        # id, so re-approving an already-approved account -- which this
        # endpoint happily allows -- does not stack a second row.
        background_tasks.add_task(
            notify_application_decided,
            db,
            user_id=user.id,
            user_name=user.name,
            therapist_id=getattr(therapist_row, "id", None) or therapist_id,
            approved=True,
        )
    return result


@router.put("/therapists/{therapist_id}/reject", response_model=AdminTherapistData)
async def reject_therapist_admin(
    therapist_id: str,
    data: AdminRejectRequest,
    background_tasks: BackgroundTasks,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await reject_admin_therapist(db, therapist_id, data.note)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await log_admin_activity(
        db, _.id, "REJECT_THERAPIST", "Therapist", therapist_id,
        {"name": result.get("name"), "note": data.note},
    )
    from app.services.notification import log_admin_notification
    await log_admin_notification(
        db,
        category="verification",
        message=f"Therapist **{result.get('name', 'Unknown')}** application was rejected",
        action_type="therapist",
        action_id=therapist_id,
    )
    therapist_row, user = await resolve_therapist_user(db, therapist_id)
    if user and user.status == "REJECTED":
        background_tasks.add_task(
            send_application_rejected_email,
            user.email,
            user.name,
            data.note or "",
        )
        background_tasks.add_task(
            notify_application_decided,
            db,
            user_id=user.id,
            user_name=user.name,
            therapist_id=getattr(therapist_row, "id", None) or therapist_id,
            approved=False,
            note=data.note or "",
        )
    return result


@router.delete("/therapists/{therapist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_therapist_admin(
    therapist_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    deleted = await delete_admin_therapist(db, therapist_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await log_admin_activity(
        db, _.id, "DELETE_THERAPIST", "Therapist", therapist_id,
    )


@router.get("/patients", response_model=AdminPatientListResponse)
async def list_patients_admin(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    status: str | None = None,
    city: str | None = None,
    therapistId: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "asc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_admin_patients(
        db,
        skip=skip,
        limit=limit,
        search=search,
        date_from=dateFrom,
        date_to=dateTo,
        status=status,
        city=city,
        therapist_id=therapistId,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return AdminPatientListResponse(items=items, total=total)


@router.get("/patients/{patient_id}", response_model=AdminPatientData)
async def get_patient_admin(
    patient_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await get_admin_patient(db, patient_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.put("/patients/{patient_id}", response_model=AdminPatientData)
async def update_patient_admin(
    patient_id: str,
    data: AdminPatientUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await update_admin_patient(
        db, patient_id, data.model_dump(exclude_none=True)
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await log_admin_activity(
        db, _.id, "UPDATE_PATIENT", "Patient", patient_id,
        {"name": result.get("name")},
    )
    return result


@router.delete("/patients/{patient_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_patient_admin(
    patient_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    deleted = await delete_admin_patient(db, patient_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await log_admin_activity(
        db, _.id, "DELETE_PATIENT", "Patient", patient_id,
    )


@router.get("/dashboard/stats", response_model=AdminDashboardStats)
async def dashboard_stats(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await get_admin_dashboard_stats(db)


@router.get("/dashboard/earnings", response_model=AdminEarningsResponse)
async def dashboard_earnings(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await get_admin_earnings(db)


@router.get("/dashboard/earnings-trend", response_model=AdminEarningsTrendResponse)
async def dashboard_earnings_trend(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await get_admin_earnings_trend(db)


@router.get("/dashboard/recent-activity", response_model=list[AdminRecentActivity])
async def dashboard_recent_activity(
    limit: int = 10,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await get_admin_recent_activity(db, limit)


@router.get("/bookings", response_model=AdminBookingListResponse)
async def list_bookings_admin(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status: str | None = None,
    patientId: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_admin_bookings(
        db,
        skip=skip,
        limit=limit,
        search=search,
        status=status,
        patient_id=patientId,
        date_from=dateFrom,
        date_to=dateTo,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return AdminBookingListResponse(items=items, total=total)


@router.get("/bookings/new-count")
async def new_booking_count(
    since: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma =Depends(get_db),
):
    where: dict = {}
    if since:
        from datetime import datetime as dt
        try:
            parsed = dt.fromisoformat(since.replace("Z", "+00:00"))
            where["createdAt"] = {"gt": parsed}
        except (ValueError, TypeError):
            pass

    count = await db.session.count(where=where)
    return {"count": count}


@router.get("/running-visits", response_model=AdminRunningVisitListResponse)
async def list_running_visits(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Visits whose clock is running right now.

    The stale sweep runs first so an abandoned visit (forgotten End) is already
    closed by the time the admin looks, instead of showing a 14-hour timer.
    """
    from app.services.session import expire_stale_running_sessions

    await expire_stale_running_sessions(db)
    items = await get_admin_running_visits(db)
    return AdminRunningVisitListResponse(items=items, total=len(items))


@router.put("/bookings/{session_id}/completion", response_model=SessionResponse)
async def set_booking_completion(
    session_id: str,
    data: AdminCompletionUpdate,
    admin_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin: settle a completed visit the patient disputed or never answered.

    `confirmed: true` records the patient's confirmation (which releases the
    therapist's earnings) and leaves any dispute standing as history.
    `confirmed: false` changes nothing: the dispute stays open.
    """
    session, error = await session_completion.admin_set_completion(
        db, session_id, data.confirmed, admin_user.id
    )
    if error == session_completion.NOT_FOUND:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found.")
    if error == session_completion.NOT_COMPLETED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=session_completion.NOT_COMPLETED_MESSAGE,
        )
    return SessionResponse.model_validate(session)


@router.post("/sessions/{session_id}/reset", response_model=SessionResponse)
async def reset_session_route(
    session_id: str,
    background_tasks: BackgroundTasks,
    admin_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
    data: AdminSessionResetRequest | None = None,
):
    """Admin: reopen a completed visit so the therapist can run it again.

    The therapist ended the visit too early and the admin undoes it. The timer
    fields go back to a clean slate and the visit returns to ``SCHEDULED``, so
    the therapist's normal Start flow takes over again. Settlement bookkeeping
    and the referral award the end wrote are taken back first, so the visit can
    be run -- and ended -- again without paying or awarding twice.
    """
    session, error = await reset_session_to_scheduled(
        db, session_id, admin_user_id=admin_user.id, reason=data.reason if data else None
    )
    if error == "NOT_FOUND":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    if error == "NOT_COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a completed visit can be reset.",
        )
    return SessionResponse.model_validate(session)


@router.get(
    "/sessions/pending-requests",
    response_model=AdminRescheduleRequestListResponse,
)
async def list_pending_reschedule_requests(
    requestType: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Sessions a therapist has asked admin to reschedule or decline.

    ``requestType`` (``RESCHEDULE_REQUESTED`` or ``DECLINE_REQUESTED``) narrows
    the list to one kind; without it both are returned.
    """
    if requestType and requestType not in (
        "RESCHEDULE_REQUESTED",
        "DECLINE_REQUESTED",
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="requestType must be 'RESCHEDULE_REQUESTED' or 'DECLINE_REQUESTED'",
        )
    items = await list_pending_requests(db, requestType)
    return AdminRescheduleRequestListResponse(
        items=[AdminRescheduleRequestData(**item) for item in items],
        total=len(items),
    )


@router.post("/sessions/{session_id}/resolve-request")
async def resolve_reschedule_request(
    session_id: str,
    data: AdminResolveRescheduleRequest,
    background_tasks: BackgroundTasks,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Approve or decline a therapist's reschedule/decline request."""
    if data.action not in ("approve", "decline"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="action must be 'approve' or 'decline'",
        )

    session = await get_or_404(db, "session", session_id)
    request_type = session.status
    if request_type not in ("RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This session has no pending request.",
        )

    updated, error = await resolve_session_request(
        db,
        session_id,
        data.action,
        new_date=data.newDate,
        new_time=data.newTime,
    )
    if error == "MISSING_SLOT":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A new date and time are required to approve a reschedule.",
        )
    if error == INVALID_SLOT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The new date must be YYYY-MM-DD and the time HH:MM.",
        )
    if error == "CONFLICT":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That time slot is already booked — please choose another.",
        )
    if error == PATIENT_CONFLICT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The patient already has a visit at that time — please choose another.",
        )
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)

    approved = data.action == "approve"
    # The note explains a refusal; an approval needs none.
    note = (data.note or "").strip() if not approved else ""
    metadata = {"requestType": request_type, "action": data.action}
    if approved and request_type == "RESCHEDULE_REQUESTED":
        metadata.update(newDate=data.newDate, newTime=data.newTime)
    if note:
        metadata["note"] = note
    await log_admin_activity(
        db,
        _.id,
        "RESOLVE_SESSION_REQUEST",
        "Session",
        session_id,
        metadata,
    )
    background_tasks.add_task(
        notify_request_resolved,
        db,
        session_id,
        request_type=request_type,
        approved=approved,
        note=note,
    )
    return updated


@router.get("/complaints/new-count")
async def new_complaint_count(
    since: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma =Depends(get_db),
):
    where: dict = {}
    if since:
        from datetime import datetime as dt
        try:
            parsed = dt.fromisoformat(since.replace("Z", "+00:00"))
            where["createdAt"] = {"gt": parsed}
        except (ValueError, TypeError):
            pass

    count = await db.complaint.count(where=where)
    return {"count": count}


# ── Complaints ──


@router.get("/complaints", response_model=ComplaintListResponse)
async def list_complaints(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    type: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    complainantId: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The complaint list. Admins see everything; everyone else sees their own.

    This sits under /admin but is deliberately not admin-only: the patient and
    therapist dashboards both have a "my complaints" page, and both read it
    with `complainantId=<their id>`. That was the whole enforcement -- a query
    parameter the caller chooses -- so dropping it, or passing somebody else's
    id, returned every complaint in the system: who filed it, who it names, and
    what it says. A therapist could read the complaint filed against them along
    with the patient's name.

    So the scope is decided here from the token rather than taken from the
    request. A non-admin's `complainantId` is overwritten, not validated and
    rejected: the two dashboards already send their own id, so honouring the
    intent keeps them working while making a forged one impossible.
    """
    if current_user.role != "ADMIN":
        complainantId = current_user.id

    items, total = await get_complaints(
        db,
        skip=skip,
        limit=limit,
        search=search,
        type_filter=type,
        status=status,
        priority=priority,
        category=category,
        complainant_id=complainantId,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return ComplaintListResponse(
        items=[ComplaintResponse.model_validate(c) for c in items],
        total=total,
    )


@router.post("/complaints", response_model=ComplaintResponse, status_code=status.HTTP_201_CREATED)
async def submit_complaint(
    data: ComplaintCreate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Files a complaint. The complainant is the caller, not whoever they say.

    `complainantId` and `complainantName` arrived from the request body and
    were written straight through, so anyone with an account could file a
    fabricated safety complaint under a real patient's name and it would look
    genuine in the admin queue and in the notification it fires.

    Admins keep the ability to set them (and the type): support records
    complaints that come in by phone, and those are not filed by the admin
    personally.
    """
    payload = data.model_dump()
    if current_user.role != "ADMIN":
        payload["complainantId"] = current_user.id
        payload["complainantName"] = current_user.name
        # The admin queues are `patient` / `therapist`: who filed it. The type
        # is the caller's role, not the client's word: the mobile app sent
        # `Therapist` (who it is about), which matched neither queue.
        payload["type"] = current_user.role.lower()

    complaint = await create_complaint(db, payload)
    from app.services.notification import log_admin_notification
    await log_admin_notification(
        db,
        category="complaint",
        message=f"New complaint filed by {payload['complainantName']} against {data.againstName}",
        action_type="complaint",
        action_id=complaint.id,
    )
    return ComplaintResponse.model_validate(complaint)


@router.get("/complaints/{complaint_id}", response_model=ComplaintResponse)
async def get_complaint_by_id(
    complaint_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    complaint = await get_complaint(db, complaint_id)
    if not complaint:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return ComplaintResponse.model_validate(complaint)


@router.put("/complaints/{complaint_id}", response_model=ComplaintResponse)
async def update_complaint_by_id(
    complaint_id: str,
    data: ComplaintUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "complaint", complaint_id)
    updated = await update_complaint(
        db, complaint_id, data.model_dump(exclude_none=True)
    )
    await log_admin_activity(db, _.id, "UPDATE_COMPLAINT", "Complaint", complaint_id)
    return ComplaintResponse.model_validate(updated)


@router.put("/complaints/{complaint_id}/assign", response_model=ComplaintResponse)
async def assign_complaint_to_admin(
    complaint_id: str,
    body: AssignRequest,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "complaint", complaint_id)
    updated = await assign_complaint(db, complaint_id, body.assigneeId)
    await log_admin_activity(db, current_user.id, "ASSIGN_COMPLAINT", "Complaint", complaint_id, {"assigneeId": body.assigneeId})
    return ComplaintResponse.model_validate(updated)


@router.delete("/complaints/{complaint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_complaint_by_id(
    complaint_id: str,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "complaint", complaint_id)
    await delete_complaint(db, complaint_id)
    await log_admin_activity(db, current_user.id, "DELETE_COMPLAINT", "Complaint", complaint_id)


### -----------------Admin Acess to Patient Reports Theristp send-----------------

@router.get("/admin-reports", response_model=AdminReportListResponse)
async def list_reports_admin(
    patientId: str | None = None,
    therapistId: str | None = None,
    skip: int = 0,
    limit: int = 10,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    where = {}

    if patientId:
        where["patientId"] = patientId
    if therapistId:
        where["therapistId"] = therapistId

    reports = await db.report.find_many(
        where=where,
        include={
            "patient": True,
            "therapist": {"include": {"user": True}},
        },
        order={"createdAt": "desc"},
        skip=skip,
        take=limit,
    )
    total = await db.report.count(where=where)

    items = [
        AdminReportData(
            id=r.id,
            patient_id=r.patientId,
            patient_name=r.patient.name if r.patient else None,
            therapist_id=r.therapistId,
            therapist_name=(
                r.therapist.user.name if r.therapist and r.therapist.user else None
            ),
            session_id=r.sessionId,
            title=r.title,
            content=r.content,
            file_url=r.fileUrl,
            created_at=r.createdAt.isoformat(),
            updated_at=r.updatedAt.isoformat(),
        )
        for r in reports
    ]

    return AdminReportListResponse(items=items, total=total)


# ── Service Areas ──


@router.get("/service-areas", response_model=ServiceAreaListResponse)
async def list_service_areas(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "asc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_service_areas(
        db,
        skip=skip,
        limit=limit,
        search=search,
        status=status,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return ServiceAreaListResponse(items=items, total=total)


@router.get("/service-areas/{area_id}", response_model=ServiceAreaResponse)
async def get_service_area_by_id(
    area_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await get_service_area(db, area_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.post("/service-areas", response_model=ServiceAreaResponse, status_code=status.HTTP_201_CREATED)
async def create_service_area_endpoint(
    data: ServiceAreaCreate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await create_service_area(db, data.model_dump())


@router.put("/service-areas/{area_id}", response_model=ServiceAreaResponse)
async def update_service_area_endpoint(
    area_id: str,
    data: ServiceAreaUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await update_service_area(db, area_id, data.model_dump(exclude_none=True))
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.delete("/service-areas/{area_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service_area_endpoint(
    area_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    deleted = await delete_service_area(db, area_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


@router.post("/service-areas/{area_id}/assign", response_model=ServiceAreaResponse)
async def assign_therapist_to_area_endpoint(
    area_id: str,
    data: TherapistAssignRequest,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await assign_therapist_to_area(db, area_id, data.therapistId)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


# ── Performance ──


@router.get("/performance", response_model=AdminPerformanceListResponse)
async def list_performance(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status: str | None = None,
    minRating: float | None = None,
    sortBy: str | None = None,
    sortOrder: str = "asc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_admin_performance(
        db,
        skip=skip,
        limit=limit,
        search=search,
        status=status,
        min_rating=minRating,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return AdminPerformanceListResponse(items=items, total=total)


@router.get("/performance/{therapist_id}", response_model=AdminPerformanceData)
async def get_performance_detail(
    therapist_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await get_admin_performance_detail(db, therapist_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.put("/performance/{therapist_id}", response_model=AdminPerformanceData)
async def update_performance(
    therapist_id: str,
    data: AdminPerformanceUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await update_admin_performance(
        db, therapist_id, data.model_dump(exclude_none=True)
    )
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.put("/performance/{therapist_id}/resolve", response_model=AdminPerformanceData)
async def resolve_performance(
    therapist_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await resolve_therapist(db, therapist_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.post("/performance/{therapist_id}/schedule-review")
async def schedule_therapist_review(
    therapist_id: str,
    data: ScheduleReviewRequest,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await schedule_review(db, therapist_id, data.model_dump())
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.put("/performance/{therapist_id}/remove")
async def remove_therapist_from_team(
    therapist_id: str,
    data: RemoveFromTeamRequest,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await remove_from_team(db, therapist_id, data.reason)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return result


@router.delete("/performance/{therapist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_performance(
    therapist_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    deleted = await delete_admin_performance(db, therapist_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


# ── Verifications ──


@router.get("/verifications", response_model=VerificationListResponse)
async def list_verifications(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    documentType: str | None = None,
    status: str | None = None,
    severity: str | None = None,
    reportedBy: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_verifications(
        db,
        skip=skip,
        limit=limit,
        search=search,
        document_type=documentType,
        status=status,
        severity=severity,
        reported_by=reportedBy,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return VerificationListResponse(items=[VerificationResponse(**i) for i in items], total=total)


@router.post("/verifications", response_model=VerificationResponse, status_code=status.HTTP_201_CREATED)
async def create_verification_endpoint(
    data: VerificationCreate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    therapist = await db.therapist.find_unique(where={"id": data.therapistId})
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Therapist not found")
    payload = data.model_dump()
    result = await create_verification(db, payload)
    return VerificationResponse(**result)


@router.put("/verifications/{verification_id}", response_model=VerificationResponse)
async def update_verification_endpoint(
    verification_id: str,
    data: VerificationUpdate,
    background_tasks: BackgroundTasks,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await get_verification(db, verification_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    payload = data.model_dump(exclude_none=True)
    if "expires" in payload and payload["expires"] == "":
        payload["expires"] = None
    result = await update_verification(db, verification_id, payload)

    # Notify the therapist in the background once their account status
    # actually changes — email delivery must not block the admin response.
    user = existing.therapist.user if existing.therapist else None
    if user:
        new_status = payload.get("status")
        if new_status == "Verified" and user.status != "APPROVED":
            temp_password = None
            if getattr(user, "mustChangePassword", False):
                # Therapist applied without a password — issue a temporary
                # password that is emailed to them so they can log in and set
                # their own.
                temp_password = await set_temporary_password(db, user.id)
            background_tasks.add_task(
                send_account_verified_email,
                user.email,
                user.name,
                temp_password,
                user.email,
            )
            background_tasks.add_task(
                notify_application_decided,
                db,
                user_id=user.id,
                user_name=user.name,
                therapist_id=existing.therapistId,
                approved=True,
            )
        elif new_status == "Rejected" and user.status != "APPROVED":
            background_tasks.add_task(
                send_application_rejected_email,
                user.email,
                user.name,
                payload.get("note") or "",
            )
            background_tasks.add_task(
                notify_application_decided,
                db,
                user_id=user.id,
                user_name=user.name,
                therapist_id=existing.therapistId,
                approved=False,
                note=payload.get("note") or "",
            )
        elif new_status in ("Verified", "Rejected"):
            # A verdict on a document of an approved therapist (a replacement):
            # the account is untouched, they only hear about the document.
            background_tasks.add_task(
                notify_document_decided,
                db,
                user_id=user.id,
                therapist_id=existing.therapistId,
                document=existing.documentType,
                approved=new_status == "Verified",
                note=payload.get("note"),
            )

    new_status = payload.get("status")
    if new_status == "Verified":
        action, meta = "APPROVE_VERIFICATION", {}
    elif new_status == "Rejected":
        action, meta = "REJECT_VERIFICATION", {"note": payload.get("note")}
    else:
        action, meta = "UPDATE_VERIFICATION", {"status": new_status}
    await log_admin_activity(
        db, _.id, action, "Verification", verification_id, meta,
    )

    return VerificationResponse(**result)


@router.put("/verifications/{verification_id}/suspend")
async def suspend_therapist_bookings(
    verification_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await get_verification(db, verification_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    result = await update_verification(db, verification_id, {"status": "Expired"})
    await log_admin_activity(
        db, _.id, "SUSPEND_VERIFICATION", "Verification", verification_id,
    )
    return VerificationResponse(**result)


@router.delete("/verifications/{verification_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_verification_endpoint(
    verification_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await get_verification(db, verification_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await delete_verification(db, verification_id)
    await log_admin_activity(
        db, _.id, "DELETE_VERIFICATION", "Verification", verification_id,
    )


# ── Refunds ──


@router.get("/refunds", response_model=RefundListResponse)
async def list_refunds(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    reason: str | None = None,
    status: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_refunds(
        db,
        skip=skip,
        limit=limit,
        search=search,
        reason=reason,
        status=status,
        date_from=dateFrom,
        date_to=dateTo,
        sort_by=sortBy,
        sort_order=sortOrder,
    )
    return RefundListResponse(items=[RefundResponse(**i) for i in items], total=total)


@router.get("/refunds/stats", response_model=RefundStatsResponse)
async def refund_stats(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await get_refund_stats(db)


@router.get("/refunds/{refund_id}", response_model=RefundResponse)
async def get_refund_by_id(
    refund_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await get_refund(db, refund_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return RefundResponse(**result)


@router.post("/refunds", response_model=RefundResponse, status_code=status.HTTP_201_CREATED)
async def create_refund_endpoint(
    data: RefundCreate,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    patient = await db.user.find_unique(where={"id": data.patientId})
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found")
    result = await create_refund(db, data.model_dump())
    await log_admin_activity(db, current_user.id, "CREATE_REFUND", "Refund", result["id"], {"amount": data.amount})
    from app.services.notification import log_admin_notification
    await log_admin_notification(
        db,
        category="refund",
        message=f"Refund requested (Rs {data.amount:,.0f}) by {patient.name}",
        action_type="refund",
        action_id=result["id"],
    )
    # The admin feed above tells the office; this tells the patient whose
    # money it is.
    background_tasks.add_task(
        notify_refund_opened,
        db,
        result["id"],
        patient_user_id=data.patientId,
        amount=data.amount,
        booking_id=data.bookingId,
    )
    return RefundResponse(**result)


@router.post("/refunds/manual-case", response_model=ManualCaseResponse)
async def create_manual_refund_case(
    payload: ManualCaseCreate,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await create_manual_case(db, payload.model_dump(), current_user.id)


@router.put("/refunds/{refund_id}", response_model=RefundResponse)
async def update_refund_by_id(
    refund_id: str,
    data: RefundUpdate,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await get_or_404(db, "refund", refund_id)
    fields = data.model_dump(exclude_none=True)
    previous_status = status_of(existing)
    if STATUS_MAP.get(fields.get("status")) == previous_status:
        fields.pop("status")  # A re-save of the form, not a decision.
    _check_refund_decision(fields.get("status"), previous_status)
    # Approving a refund linked to a payment *starts* the payout: the case goes
    # to PROCESSING for an admin to send, and is only COMPLETED once they have
    # recorded it. With no payout details yet it waits as APPROVED while the
    # patient is asked. Unlinked legacy cases simply stay APPROVED.
    linked = bool(getattr(existing, "paymentId", None))
    execute = fields.get("status") == "Approved" and linked
    needs_details = execute and not settings.refunds_auto_execute and not has_destination(existing)
    if execute and not needs_details:
        fields.pop("status")
    updated = await update_refund(db, refund_id, fields)
    if execute and not needs_details:
        try:
            await execute_refund(db, refund_id, actor_id=current_user.id)
        except RefundError as exc:
            raise HTTPException(status_code=exc.code, detail=str(exc))
        updated = await get_refund(db, refund_id)
    action = "UPDATE_REFUND"
    if data.status:
        if data.status == "Approved":
            action = "APPROVE_REFUND"
        elif data.status == "Denied":
            action = "DENY_REFUND"
    # Only a decision is news. This endpoint is also used to correct amounts
    # and notes, and re-saving a decided refund must not tell the patient
    # twice -- hence the transition guard as well as the producer's own key.
    if action in ("APPROVE_REFUND", "DENY_REFUND") and previous_status not in (
        "APPROVED",
        "DENIED",
    ):
        if needs_details:
            background_tasks.add_task(
                notify_refund_details_needed,
                db,
                refund_id,
                patient_user_id=updated.get("patientId"),
                amount=updated.get("amount"),
            )
        else:
            background_tasks.add_task(
                notify_refund_decided,
                db,
                refund_id,
                patient_user_id=updated.get("patientId"),
                decision="APPROVED" if action == "APPROVE_REFUND" else "DENIED",
                amount=updated.get("amount"),
                deny_reason=updated.get("denyReason"),
            )
    await log_admin_activity(db, current_user.id, action, "Refund", refund_id, {"status": data.status})
    return RefundResponse(**updated)


def _check_refund_decision(new_status: str | None, current: str) -> None:
    """Payouts move through their own endpoints, so a form can never mark
    money as sent, or deny a refund that is on its way."""
    if new_status is None:
        return
    if new_status not in ("Approved", "Denied", "Pending"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use the payout actions to change this refund.",
        )
    if new_status == "Pending" or current in ("PROCESSING", "COMPLETED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A {current.lower()} refund cannot be changed to {new_status.lower()}.",
        )


async def _refund_execution(db, refund_id: str, action: str, admin_id: str, run) -> RefundExecutionResponse:
    await get_or_404(db, "refund", refund_id)
    try:
        execution = await run()
    except RefundError as exc:
        raise HTTPException(status_code=exc.code, detail=str(exc))
    await log_admin_activity(db, admin_id, action, "Refund", refund_id, {"status": execution.get("status")})
    return RefundExecutionResponse(
        refund=RefundResponse(**(await get_refund(db, refund_id))),
        execution=execution,
    )


@router.post("/refunds/{refund_id}/execute", response_model=RefundExecutionResponse)
async def execute_refund_by_id(
    refund_id: str,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Put a failed refund back in the queue to be paid."""
    return await _refund_execution(
        db, refund_id, "EXECUTE_REFUND", current_user.id,
        lambda: execute_refund(db, refund_id, actor_id=current_user.id),
    )


@router.post("/refunds/{refund_id}/claim", response_model=RefundExecutionResponse)
async def claim_refund_payout(
    refund_id: str,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Take this payout, so no other admin sends the same money."""
    return await _refund_execution(
        db, refund_id, "CLAIM_REFUND", current_user.id,
        lambda: claim_payout(db, refund_id, actor_id=current_user.id),
    )


@router.post("/refunds/{refund_id}/release", response_model=RefundExecutionResponse)
async def release_refund_payout(
    refund_id: str,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Hand a claimed payout back to the queue."""
    return await _refund_execution(
        db, refund_id, "RELEASE_REFUND", current_user.id,
        lambda: release_payout(db, refund_id),
    )


@router.put("/refunds/{refund_id}/payout-details", response_model=RefundExecutionResponse)
async def set_refund_payout_details(
    refund_id: str,
    body: PayoutDetails,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Enter or correct where a refund goes, for example after a phone call."""
    await get_or_404(db, "refund", refund_id)
    await set_payout_details(db, refund_id, body.model_dump())
    return await _refund_execution(
        db, refund_id, "SET_REFUND_PAYOUT_DETAILS", current_user.id,
        lambda: execute_refund(db, refund_id, actor_id=current_user.id),
    )


@router.post("/refunds/{refund_id}/mark-completed", response_model=RefundExecutionResponse)
async def mark_refund_completed_by_id(
    refund_id: str,
    body: RefundCompleteRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Record the payout an admin just made."""
    result = await _refund_execution(
        db, refund_id, "COMPLETE_REFUND", current_user.id,
        lambda: mark_refund_completed(
            db,
            refund_id,
            actor_id=current_user.id,
            provider_refund_id=body.providerRefundId,
            paid_via=body.paidVia,
            paid_on=body.paidOn,
            proof_url=body.proofUrl,
            admin_note=body.adminNote,
            payee_name_confirmed=body.payeeNameConfirmed,
        ),
    )
    background_tasks.add_task(
        notify_refund_completed,
        db,
        refund_id,
        patient_user_id=result.refund.patientId,
        amount=result.refund.amount,
        paid_via=(result.refund.payout or {}).get("paidVia"),
        reference=(result.refund.payout or {}).get("reference"),
    )
    return result


@router.post("/refunds/{refund_id}/mark-failed", response_model=RefundExecutionResponse)
async def mark_refund_failed_by_id(
    refund_id: str,
    body: RefundFailRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Record that a payout could not be sent. It can be retried, and when the
    patient's details were wrong they are asked for them again."""
    result = await _refund_execution(
        db, refund_id, "FAIL_REFUND", current_user.id,
        lambda: mark_refund_failed(
            db,
            refund_id,
            actor_id=current_user.id,
            reason=body.reason,
            details_wrong=body.detailsWrong,
        ),
    )
    background_tasks.add_task(
        notify_refund_details_needed if body.detailsWrong else notify_refund_delayed,
        db,
        refund_id,
        patient_user_id=result.refund.patientId,
        amount=result.refund.amount,
    )
    return result


@router.get("/refunds/{refund_id}/transactions", response_model=list[RefundTransactionResponse])
async def list_refund_transactions(
    refund_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Every provider execution of this refund case, newest first."""
    await get_or_404(db, "refund", refund_id)
    rows = await db.refundtransaction.find_many(
        where={"refundId": refund_id}, order={"createdAt": "desc"}
    )
    return [RefundTransactionResponse.model_validate(r) for r in rows or []]


@router.put("/refunds/{refund_id}/assign", response_model=RefundResponse)
async def assign_refund_to_admin(
    refund_id: str,
    body: AssignRequest,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "refund", refund_id)
    updated = await assign_refund(db, refund_id, body.assigneeId)
    await log_admin_activity(db, current_user.id, "ASSIGN_REFUND", "Refund", refund_id, {"assigneeId": body.assigneeId})
    return RefundResponse(**updated)


@router.delete("/refunds/{refund_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_refund_by_id(
    refund_id: str,
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await get_or_404(db, "refund", refund_id)
    # A refund that reached the provider is part of the payment's history.
    if str(getattr(existing.status, "value", existing.status)) in ("PROCESSING", "COMPLETED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A refund that was sent to the provider cannot be deleted.",
        )
    await delete_refund(db, refund_id)
    await log_admin_activity(db, current_user.id, "DELETE_REFUND", "Refund", refund_id)


# ── Activity Log ──


@router.get("/activity-log")
async def list_activity_log(
    skip: int = 0,
    limit: int = 50,
    adminId: str | None = None,
    targetType: str | None = None,
    actionType: str | None = None,
    search: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total = await get_activity_logs(
        db, skip=skip, limit=limit,
        admin_id=adminId, target_type=targetType, action_type=actionType,
        search=search, date_from=dateFrom, date_to=dateTo,
    )
    return {
        "items": items,
        "total": total,
    }
