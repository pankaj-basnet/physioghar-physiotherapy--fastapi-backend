from datetime import date, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from prisma import Prisma

from app import get_admin_user, get_current_user, get_db
from app.clock import nepal_midnight_utc, nepal_now, nepal_today, to_nepal
from app.services.activity_log import log_admin_activity
from app.services.availability import approve_block_request, reject_block_request
from app.services.notification_events import notify_block_request_decided
from app.services.admin import summarise_visit_lengths
from app.services.payments.revenue import HELD_STATUSES, fully_refunded_sessions, net_amount
from app.services.notification import (
    list_admin_notifications,
    mark_notification_read,
    mark_all_notifications_read,
)
from app.services.phone import phone_columns
from app.services.review_rules import average_rating

router = APIRouter(prefix="/admin", tags=["Admin Extras"])


def _parse_nepal_day(value: str | None) -> datetime | None:
    """A `YYYY-MM-DD` filter as naive UTC at that Nepal midnight.

    Prisma stores instants as naive UTC; comparing them against a Nepal date
    directly would shift the boundary by 5h45m.
    """
    if not value:
        return None
    try:
        day = datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    return nepal_midnight_utc(day).replace(tzinfo=None)


def _analytics_window(date_range: str | None) -> dict:
    """Prisma `date` filter for the admin's range picker.

    "this-month" is the current calendar month, "last-3"/"last-6" start at the
    first day of the month that many months back. The window is open-ended at
    today; future sessions belong to no report yet.
    """
    months = {"last-3": 3, "last-6": 6}.get(date_range or "", 1)
    start = nepal_today().replace(day=1)
    for _ in range(months - 1):
        start = (start - timedelta(days=1)).replace(day=1)
    return {"gte": datetime.combine(start, datetime.min.time())}


# ── Payments management ──


@router.get("/payments")
async def list_admin_payments(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status_filter: str | None = Query(None, alias="status"),
    method: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    where: dict = {}
    if search:
        where["OR"] = [
            {"user": {"name": {"contains": search, "mode": "insensitive"}}},
            {"user": {"email": {"contains": search, "mode": "insensitive"}}},
        ]
    if status_filter:
        # The web says "Paid"/"Refunded"; the stored values are COMPLETED/REFUNDED.
        value = status_filter.upper()
        where["status"] = {"PAID": "COMPLETED", "REFUND": "REFUNDED"}.get(value, value)
    if method:
        where["method"] = {"contains": method, "mode": "insensitive"}
    # Admin filters pick Nepal calendar days; payment timestamps are stored as
    # naive UTC, so convert before comparing.
    created: dict = {}
    start = _parse_nepal_day(dateFrom)
    if start is not None:
        created["gte"] = start
    end = _parse_nepal_day(dateTo)
    if end is not None:
        created["lt"] = end + timedelta(days=1)
    if created:
        where["createdAt"] = created

    total = await db.payment.count(where=where)
    payments = await db.payment.find_many(
        where=where,
        include={"user": True},
        order={"createdAt": sortOrder},
        skip=skip,
        take=limit,
    )
    # What each payment was for, in one query, so the admin page's Therapist
    # column is not blank.
    from app.services.payment import therapy_details

    details = await therapy_details(db, payments)
    items = []
    for p in payments:
        user = p.user if hasattr(p, "user") and p.user else None
        therapy = details.get(p.id, {})
        session_date = therapy.get("sessionDate")
        items.append({
            "id": p.id,
            "userId": p.userId,
            "userName": user.name if user else "Unknown",
            "userEmail": user.email if user else "",
            "amount": float(p.amount or 0),
            "method": p.method or "",
            "status": p.status,
            "currency": p.currency or "NPR",
            "sessionId": p.sessionId,
            "platformFee": float(p.platformFee or 0),
            "paymentType": p.paymentType or "",
            "createdAt": p.createdAt.isoformat() if p.createdAt else "",
            "therapistId": therapy.get("therapistId"),
            "therapistName": therapy.get("therapistName") or "",
            "therapistSpecialty": therapy.get("therapistSpecialty"),
            "sessionDate": session_date.isoformat() if session_date else None,
            "sessionTime": therapy.get("sessionTime"),
            "sessionType": therapy.get("sessionType"),
            "packagePurchaseId": getattr(p, "packagePurchaseId", None),
            "packageName": therapy.get("packageName"),
            "packageStatus": therapy.get("packageStatus"),
        })
    return {"items": items, "total": total}


@router.get("/payments/stats")
async def admin_payment_stats(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    month_start = nepal_midnight_utc(nepal_today().replace(day=1))

    total_payments = await db.payment.count()
    all_held = await db.payment.find_many(where={"status": {"in": HELD_STATUSES}})
    total_amount = sum(net_amount(p) for p in all_held)

    month_count = await db.payment.count(
        where={"createdAt": {"gte": month_start.replace(tzinfo=None)}}
    )
    month_held = await db.payment.find_many(
        where={
            "status": {"in": HELD_STATUSES},
            "createdAt": {"gte": month_start.replace(tzinfo=None)},
        }
    )
    month_amount = sum(net_amount(p) for p in month_held)

    return {
        "totalPayments": total_payments,
        "totalAmount": total_amount,
        "monthPayments": month_count,
        "monthAmount": month_amount,
    }


@router.put("/payments/{payment_id}")
async def update_admin_payment(
    payment_id: str,
    data: dict,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin edit of a payment. Status changes go through the state machine
    (and are audited); the amount of captured money cannot be rewritten."""
    from app.services.payments.money import quantize
    from app.services.payments.state import (
        ALL_STATUSES, CAPTURED_STATUSES, InvalidTransition, status_of, transition_payment,
    )

    existing = await db.payment.find_unique(where={"id": payment_id})
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    other_fields = {}
    if data.get("method") is not None:
        other_fields["method"] = data["method"]
    if data.get("amount") is not None:
        if status_of(existing) in CAPTURED_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The amount of a settled payment cannot be changed; refund it instead.",
            )
        try:
            other_fields["amount"] = quantize(data["amount"])
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid amount")

    updated = existing
    if data.get("status") is not None:
        # The web's "Paid"/"Refunded" used to be stored verbatim, and a payment
        # whose status is not "COMPLETED" drops out of every revenue sum.
        aliases = {"PAID": "COMPLETED", "REFUND": "REFUNDED"}
        value = str(data["status"]).upper()
        value = aliases.get(value, value)
        if value not in ALL_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="status must be one of " + ", ".join(ALL_STATUSES),
            )
        try:
            updated, _changed = await transition_payment(
                db, existing, value, source="admin", actor_id=_.id,
                detail=str(data.get("reason") or "admin payment edit")[:300],
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if other_fields:
        updated = await db.payment.update(where={"id": payment_id}, data=other_fields)
    if updated is existing and not other_fields:
        return {"id": existing.id, "status": existing.status}
    await log_admin_activity(
        db, _.id, "UPDATE_PAYMENT", "Payment", payment_id,
        {"status": updated.status, "amount": float(updated.amount or 0)},
    )
    return {"id": updated.id, "status": updated.status, "amount": float(updated.amount or 0)}


@router.post("/payments/{payment_id}/refund")
async def open_payment_refund(
    payment_id: str,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Open a refund case for what is still held on a payment. Moves no money:
    the case is approved and executed on the refunds page like any other."""
    from app.services.payments.booking import open_refund_case
    from app.services.payments.refunds import REFUNDABLE_PAYMENT_STATUSES, refundable_amount
    from app.services.payments.state import status_of

    payment = await db.payment.find_unique(where={"id": payment_id})
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    if status_of(payment) not in REFUNDABLE_PAYMENT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a paid payment can be refunded.",
        )
    if await refundable_amount(db, payment) <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Nothing is left to refund on this payment.",
        )
    refund = await open_refund_case(
        db, payment, note="Opened from the payments page", reason="OTHER", source="ADMIN_MANUAL"
    )
    if refund is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The refund case could not be opened. Please try again.",
        )
    await log_admin_activity(
        db, admin.id, "OPEN_PAYMENT_REFUND", "Payment", payment_id, {"refundId": refund.id},
    )
    return {"refundId": refund.id, "amount": float(refund.amount)}


@router.delete("/payments/{payment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_payment(
    payment_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Delete a payment that never captured money. Captured payments are a
    financial record: they can be refunded, never deleted."""
    from app.services.payments.state import CAPTURED_STATUSES, status_of

    existing = await db.payment.find_unique(where={"id": payment_id})
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if status_of(existing) in CAPTURED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A settled payment cannot be deleted; refund it instead.",
        )
    await db.payment.delete(where={"id": payment_id})
    await log_admin_activity(
        db, _.id, "DELETE_PAYMENT", "Payment", payment_id,
        {"status": existing.status, "amount": float(existing.amount or 0)},
    )


# ── Payouts (derived from completed sessions) ──


@router.get("/payouts")
async def list_admin_payouts(
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status: str | None = None,
    method: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    therapistId: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Monthly payouts, one row per therapist per month.

    A payout is not stored: it is derived from that therapist's COMPLETED
    sessions for the month. The month is only "Paid" once it has ended, so the
    current month stays Pending.
    """
    from collections import defaultdict

    sessions = await db.session.find_many(
        where={"status": "COMPLETED"},
        include={"therapist": True},
        order={"date": "desc"},
    )

    session_ids = [s.id for s in sessions]
    payments = (
        await db.payment.find_many(where={"sessionId": {"in": session_ids}})
        if session_ids
        else []
    )
    payment_method = {p.sessionId: (p.method or "") for p in payments}
    # A visit whose money all went back to the patient earns the therapist nothing.
    refunded = fully_refunded_sessions(payments)

    monthly: dict = defaultdict(
        lambda: {"earnings": 0.0, "sessions": 0, "methods": set(), "therapist": ""}
    )
    for s in sessions:
        if not s.date or s.id in refunded:
            continue
        month = s.date.strftime("%Y-%m")
        key = (s.therapistId, month)
        therapist = getattr(s, "therapist", None)
        monthly[key]["earnings"] += s.fee or 0
        monthly[key]["sessions"] += 1
        monthly[key]["therapist"] = getattr(therapist, "name", "") or ""
        raw_method = (payment_method.get(s.id) or "").upper()
        if raw_method:
            monthly[key]["methods"].add(raw_method)

    current_month = nepal_today().strftime("%Y-%m")
    rows = []
    for (tid, month), data in monthly.items():
        methods = data["methods"]
        if "BANK" in methods:
            payout_method = "Bank"
        elif "CASH" in methods:
            payout_method = "Cash"
        else:
            payout_method = "Bank"
        rows.append({
            "id": f"payout-{month}-{tid}",
            "therapist": data["therapist"],
            "therapistId": tid,
            "amount": round(data["earnings"], 2),
            "sessionsCovered": data["sessions"],
            "method": payout_method,
            "status": "Paid" if month < current_month else "Pending",
            "date": f"{month}-28",
        })

    if therapistId:
        rows = [r for r in rows if r["therapistId"] == therapistId]
    if search and search.strip():
        q = search.strip().lower()
        rows = [r for r in rows if q in r["therapist"].lower()]
    if status:
        wanted = status.strip().lower()
        rows = [r for r in rows if r["status"].lower() == wanted]
    if method:
        wanted = method.strip().lower()
        rows = [r for r in rows if r["method"].lower() == wanted]
    # A month filter is inclusive on both ends: the UI sends full dates.
    if dateFrom:
        rows = [r for r in rows if r["date"] >= dateFrom]
    if dateTo:
        rows = [r for r in rows if r["date"] <= dateTo]

    sort_key = sortBy or "date"
    reverse = sortOrder.lower() != "asc"
    if sort_key in {"therapist", "amount", "sessionsCovered", "method", "status", "date", "id"}:
        rows.sort(key=lambda r: (r.get(sort_key) is None, r.get(sort_key)), reverse=reverse)

    paged = rows[skip:skip + limit]
    return {"items": paged, "total": len(rows)}


@router.put("/payouts/{payout_id}")
async def update_admin_payout(
    payout_id: str,
    data: dict,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return {"id": payout_id, "status": data.get("status", "Completed"), "message": "Payout updated"}


@router.delete("/payouts/{payout_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_payout(
    payout_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return None


# ── Notifications ──


@router.get("/notifications")
async def list_notifications(
    skip: int = 0,
    limit: int = 20,
    category: str | None = None,
    read: bool | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items, total, unread_count = await list_admin_notifications(
        db, skip=skip, limit=limit, category=category, read=read,
    )
    return {"items": items, "total": total, "unreadCount": unread_count}


@router.put("/notifications/read-all")
async def mark_all_notifications_read_endpoint(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    count = await mark_all_notifications_read(db)
    return {"message": "All notifications marked as read", "count": count}


@router.put("/notifications/{notification_id}")
async def mark_notification_read_endpoint(
    notification_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    result = await mark_notification_read(db, notification_id)
    if not result:
        raise HTTPException(status_code=404, detail="Notification not found")
    return result


# ── Team management (admin users) ──


@router.get("/team")
async def list_admin_team(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    admins = await db.user.find_many(
        where={"role": "ADMIN"},
        order={"createdAt": "desc"},
    )
    items = [
        {
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "role": u.role,
            "status": u.status,
            "createdAt": u.createdAt.isoformat() if u.createdAt else "",
        }
        for u in admins
    ]
    return {"items": items, "total": len(items)}


@router.post("/team/invite")
async def invite_admin_user(
    data: dict,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    from app.services.auth import hash_password
    import secrets

    email = data.get("email", "")
    name = data.get("name", "Admin User")
    existing = await db.user.find_unique(where={"email": email})
    if existing:
        raise HTTPException(status_code=409, detail="User with this email already exists")

    temp_password = secrets.token_urlsafe(12)
    user = await db.user.create(
        data={
            "name": name,
            "email": email,
            "password": hash_password(temp_password),
            "role": "ADMIN",
            "status": "APPROVED",
            "city": data.get("city", "Kathmandu"),
            **phone_columns(data.get("phone"), allow_clear=True),
        }
    )
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "message": f"Invitation sent to {email}",
    }


@router.put("/team/{user_id}")
async def update_admin_team_member(
    user_id: str,
    data: dict,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await db.user.find_unique(where={"id": user_id})
    if not existing:
        raise HTTPException(status_code=404, detail="User not found")
    update_fields = {}
    for key in ("name", "email", "role", "status"):
        if key in data and data[key] is not None:
            update_fields[key] = data[key]
    if not update_fields:
        return {"id": existing.id, "name": existing.name, "email": existing.email, "role": existing.role}
    updated = await db.user.update(where={"id": user_id}, data=update_fields)
    await log_admin_activity(
        db, _.id, "UPDATE_TEAM", "TeamMember", user_id,
        {"name": updated.name},
    )
    return {"id": updated.id, "name": updated.name, "email": updated.email, "role": updated.role}


# ── Leaves (ScheduleBlockRequest used as leaves) ──


@router.get("/leaves/stats")
async def admin_leave_stats(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    today = nepal_today().isoformat()
    this_month_start = nepal_today().replace(day=1).isoformat()
    next_month_start = nepal_today().replace(day=28) + timedelta(days=4)
    this_month_end = (next_month_start.replace(day=1) - timedelta(days=1)).isoformat()

    pending = await db.scheduleblockrequest.count(where={"status": "PENDING"})

    on_leave_today = await db.scheduleblockrequest.count(
        where={
            "status": "APPROVED",
            "dateFrom": {"lte": today},
            "dateTo": {"gte": today},
        },
    )

    approved_this_month = await db.scheduleblockrequest.count(
        where={
            "status": "APPROVED",
            "dateFrom": {"gte": this_month_start, "lte": this_month_end},
        },
    )

    # Total sessions booked within any active leave window for their therapist
    active_leaves = await db.scheduleblockrequest.find_many(
        where={"status": "APPROVED"},
    )
    bookings_affected = 0
    for leave in active_leaves:
        try:
            df = datetime.fromisoformat(leave.dateFrom)
        except (ValueError, TypeError):
            continue
        dt = leave.dateTo
        try:
            dto = datetime.fromisoformat(dt) if dt else df
        except (ValueError, TypeError):
            dto = df
        if dto < df:
            dto = df
        bookings_affected += await db.session.count(
            where={
                "therapistId": leave.therapistId,
                "date": {"gte": df, "lte": dto},
                "status": {"in": ["SCHEDULED", "IN_PROGRESS"]},
            },
        )

    return {
        "pending": pending,
        "onLeaveToday": on_leave_today,
        "approvedThisMonth": approved_this_month,
        "bookingsAffected": bookings_affected,
    }


@router.get("/leaves")
async def list_admin_leaves(
    skip: int = 0,
    limit: int = 10,
    status: str | None = None,
    search: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    where: dict = {}
    if status:
        where["status"] = status.upper()

    # Resolve therapist name search across related rows
    if search:
        therapists = await db.therapist.find_many(
            where={"name": {"contains": search, "mode": "insensitive"}},
            select={"id": True},
        )
        matching_ids = [t.id for t in therapists]
        if matching_ids:
            where["therapistId"] = {"in": matching_ids}
        else:
            where["therapistId"] = {"in": []}

    if dateFrom:
        where["dateTo"] = {"gte": dateFrom}
    if dateTo:
        where["dateFrom"] = {"lte": dateTo}

    total = await db.scheduleblockrequest.count(where=where)

    # Map sortable columns to Prisma order clauses. "therapist" sorts by the
    # linked Therapist name; "bookingsAffected" is computed post-query so it
    # falls back to createdAt ordering.
    order: dict = {"createdAt": "desc"}
    if sortBy == "therapist":
        order = {"therapist": {"name": sortOrder}}
    elif sortBy in ("dateFrom", "status", "reason"):
        order = {sortBy: sortOrder}
    requests = await db.scheduleblockrequest.find_many(
        where=where,
        order=order,
        skip=skip,
        take=limit,
    )

    items = []
    for r in requests:
        therapist = await db.therapist.find_unique(where={"id": r.therapistId})
        therapist_user = (
            await db.user.find_unique(where={"id": therapist.userId})
            if therapist
            else None
        )
        # Count booked sessions overlapping the leave window for this therapist
        bookings_affected = 0
        try:
            df = datetime.fromisoformat(r.dateFrom)
        except (ValueError, TypeError):
            df = None
        dt = r.dateTo
        try:
            dto = datetime.fromisoformat(dt) if dt else df
        except (ValueError, TypeError):
            dto = df
        if df and dto:
            if dto < df:
                dto = df
            bookings_affected = await db.session.count(
                where={
                    "therapistId": r.therapistId,
                    "date": {"gte": df, "lte": dto},
                    "status": {"in": ["SCHEDULED", "IN_PROGRESS"]},
                },
            )
        items.append({
            "id": r.id,
            "therapistId": r.therapistId,
            "therapist": therapist.name if therapist else "Unknown",
            "therapistName": therapist.name if therapist else "Unknown",
            "therapistEmail": therapist_user.email if therapist_user else "",
            "dateFrom": r.dateFrom,
            "dateTo": r.dateTo,
            "reason": r.reason,
            "status": r.status,
            "bookingsAffected": bookings_affected,
            "adminNotes": r.adminNotes,
            "createdAt": r.createdAt.isoformat() if r.createdAt else "",
        })
    return {"items": items, "total": total}


@router.put("/leaves/{leave_id}")
async def update_admin_leave(
    leave_id: str,
    data: dict,
    background_tasks: BackgroundTasks,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await db.scheduleblockrequest.find_unique(where={"id": leave_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Leave not found")

    new_status = None
    if "status" in data:
        raw_status = data["status"]
        if not isinstance(raw_status, str) or raw_status.upper() not in (
            "PENDING", "APPROVED", "REJECTED",
        ):
            raise HTTPException(status_code=422, detail="Invalid status")
        new_status = raw_status.upper()

    admin_notes = data.get("adminNotes", existing.adminNotes or "")

    # Edits to the leave itself. These are saved before any approve/reject so
    # the decision (and the sessions an approval cancels) uses the new span.
    field_updates: dict = {
        key: data[key] for key in ("dateFrom", "dateTo", "reason") if key in data
    }

    deciding = (new_status == "APPROVED" and existing.status != "APPROVED") or (
        new_status == "REJECTED" and existing.status != "REJECTED"
    )
    if deciding and field_updates:
        await db.scheduleblockrequest.update(
            where={"id": leave_id},
            data=field_updates,
        )

    if new_status == "APPROVED" and existing.status != "APPROVED":
        result = await approve_block_request(db, leave_id, admin_notes)
        if not result.get("success"):
            raise HTTPException(
                status_code=404, detail=result.get("error", "Leave not found")
            )
        if not result.get("alreadyApproved"):
            background_tasks.add_task(
                notify_block_request_decided,
                db,
                leave_id,
                therapist_id=result.get("therapistId"),
                approved=True,
                date_from=result.get("dateFrom", ""),
                date_to=result.get("dateTo", ""),
            )
        await log_admin_activity(
            db, _.id, "APPROVE_LEAVE", "LeaveRequest", leave_id,
            {"status": "APPROVED", "cancelledCount": result.get("cancelledCount", 0)},
        )
        return {
            "id": leave_id,
            "status": "APPROVED",
            "adminNotes": admin_notes,
            "cancelledCount": result.get("cancelledCount", 0),
            "affectedPatients": result.get("affectedPatients", []),
        }

    if new_status == "REJECTED" and existing.status != "REJECTED":
        result = await reject_block_request(db, leave_id, admin_notes)
        if not result.get("success"):
            raise HTTPException(
                status_code=404, detail=result.get("error", "Leave not found")
            )
        background_tasks.add_task(
            notify_block_request_decided,
            db,
            leave_id,
            therapist_id=result.get("therapistId"),
            approved=False,
            date_from=result.get("dateFrom", ""),
            date_to=result.get("dateTo", ""),
            admin_notes=admin_notes,
        )
        await log_admin_activity(
            db, _.id, "REJECT_LEAVE", "LeaveRequest", leave_id,
            {"status": "REJECTED"},
        )
        return {"id": leave_id, "status": "REJECTED", "adminNotes": admin_notes}

    update_data: dict = dict(field_updates)
    if "adminNotes" in data:
        update_data["adminNotes"] = data["adminNotes"]
    if new_status == "PENDING":
        update_data["status"] = new_status

    if not update_data:
        return {
            "id": existing.id,
            "status": existing.status,
            "adminNotes": existing.adminNotes,
        }

    updated = await db.scheduleblockrequest.update(
        where={"id": leave_id},
        data=update_data,
    )
    await log_admin_activity(
        db, _.id, "UPDATE_LEAVE", "LeaveRequest", leave_id,
        {"status": updated.status},
    )
    return {"id": updated.id, "status": updated.status, "adminNotes": updated.adminNotes}


@router.delete("/leaves/{leave_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_leave(
    leave_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await db.scheduleblockrequest.find_unique(where={"id": leave_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Leave not found")
    await db.scheduleblockrequest.delete(where={"id": leave_id})


# ── Incidents (Complaints used as incidents) ──


COMPLAINT_TO_INCIDENT_STATUS = {
    "Open": "Active",
    "In Progress": "Investigating",
    "Investigating": "Investigating",
    "Escalated": "Escalated",
    "Resolved": "Resolved",
    "Dismissed": "Resolved",
}
PRIORITY_TO_SEVERITY = {
    "Urgent": "Critical",
    "High": "High",
    "Normal": "Medium",
    "Medium": "Medium",
    "Critical": "Critical",
}


def _map_complaint_to_incident(c) -> dict:
    raw_status = getattr(c, "status", "Open") or "Open"
    raw_priority = getattr(c, "priority", "Normal") or "Normal"
    complainant_name = getattr(c, "complainantName", "") or ""
    against_name = getattr(c, "againstName", "") or ""
    ctype = getattr(c, "type", "patient") or "patient"
    return {
        "id": c.id,
        "reportedBy": "Therapist" if ctype == "therapist" else "Patient",
        "therapist": against_name if ctype == "patient" else complainant_name,
        "patient": complainant_name if ctype == "patient" else against_name,
        "severity": PRIORITY_TO_SEVERITY.get(raw_priority, "Medium"),
        "summary": getattr(c, "description", "") or "",
        "status": COMPLAINT_TO_INCIDENT_STATUS.get(raw_status, "Active"),
        "reportedAt": c.createdAt.isoformat() if c.createdAt else "",
        "assignedTo": getattr(c, "assignee", None),
        "phone": "",
    }


@router.get("/incidents")
async def list_admin_incidents(
    skip: int = 0,
    limit: int = 10,
    status: str | None = None,
    severity: str | None = None,
    reportedBy: str | None = None,
    search: str | None = None,
    sortBy: str | None = None,
    sortOrder: str = "desc",
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    # Complaints are mapped to the incident shape before filtering: the UI's
    # status/severity/report labels do not match the stored raw values, so
    # filtering in the database would silently return nothing.
    complaints = await db.complaint.find_many(order={"createdAt": "desc"})
    items = [_map_complaint_to_incident(c) for c in complaints]

    if status:
        items = [i for i in items if i["status"] == status]
    if severity:
        items = [i for i in items if i["severity"] == severity]
    if reportedBy:
        items = [i for i in items if i["reportedBy"] == reportedBy]
    if search:
        q = search.lower()
        items = [
            i for i in items
            if q in (i["therapist"] or "").lower()
            or q in (i["patient"] or "").lower()
            or q in (i["id"] or "").lower()
            or q in (i["summary"] or "").lower()
        ]

    sort_key = sortBy or "reportedAt"
    if sort_key in {"id", "reportedBy", "therapist", "patient", "severity", "summary", "status", "reportedAt"}:
        reverse = sortOrder.lower() != "asc"
        items.sort(key=lambda i: (i.get(sort_key) or ""), reverse=reverse)

    total = len(items)
    return {"items": items[skip:skip + limit], "total": total}


@router.put("/incidents/{incident_id}/escalate")
async def escalate_incident(
    incident_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await db.complaint.find_unique(where={"id": incident_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Incident not found")
    updated = await db.complaint.update(
        where={"id": incident_id},
        data={"status": "Escalated"},
    )
    return _map_complaint_to_incident(updated)


@router.put("/incidents/{incident_id}/resolve")
async def resolve_incident(
    incident_id: str,
    data: dict = {},
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await db.complaint.find_unique(where={"id": incident_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Incident not found")
    updated = await db.complaint.update(
        where={"id": incident_id},
        data={"status": "Resolved"},
    )
    result = _map_complaint_to_incident(updated)
    result["message"] = data.get("outcome", "Resolved")
    return result


# ── Analytics ──


@router.get("/analytics/stats")
async def admin_analytics_stats(
    dateRange: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    from datetime import datetime, timedelta, timezone

    months = {"last-3": 3, "last-6": 6}.get(dateRange or "", 1)
    first = nepal_today().replace(day=1)
    start_day = first
    for _ in range(months - 1):
        start_day = (start_day - timedelta(days=1)).replace(day=1)

    period_start = nepal_midnight_utc(start_day)
    prev_start = nepal_midnight_utc((start_day - timedelta(days=1)).replace(day=1))
    period_start_naive = period_start.replace(tzinfo=None)
    prev_start_naive = prev_start.replace(tzinfo=None)

    total_sessions = await db.session.count(
        where={"createdAt": {"gte": period_start_naive}}
    )
    completed = await db.session.count(
        where={"status": "COMPLETED", "createdAt": {"gte": period_start_naive}}
    )
    cancelled = await db.session.count(
        where={"status": "CANCELLED", "createdAt": {"gte": period_start_naive}}
    )
    total_patients = await db.user.count(where={"role": "PATIENT"})
    total_therapists = await db.user.count(where={"role": "THERAPIST"})

    cached_total = (cancelled / total_sessions * 100) if total_sessions > 0 else 0
    prev_cancelled = await db.session.count(
        where={"status": "CANCELLED", "createdAt": {"gte": prev_start_naive, "lt": period_start_naive}}
    )
    prev_total = await db.session.count(
        where={"createdAt": {"gte": prev_start_naive, "lt": period_start_naive}}
    )

    # Revenue from completed payments (selected range vs the range before it)
    revenue_mtd = 0.0
    revenue_last = 0.0
    for p in await db.payment.find_many(where={"status": {"in": HELD_STATUSES}}):
        if not p.createdAt:
            continue
        created = p.createdAt.replace(tzinfo=timezone.utc)
        if created >= period_start:
            revenue_mtd += net_amount(p)
        elif prev_start <= created < period_start:
            revenue_last += net_amount(p)

    def _fmt_revenue(amount: float) -> str:
        if amount >= 100000:
            return f"Rs {amount / 100000:.1f}L"
        return f"Rs {amount:,.0f}"

    revenue_change = 0.0
    if revenue_last > 0:
        revenue_change = (revenue_mtd - revenue_last) / revenue_last * 100

    # Repeat booking rate: patients with >=2 sessions (all-time vs selected range)
    patients = await db.user.find_many(where={"role": "PATIENT"}, include={"sessionsAsPatient": True})
    repeat_all = 0
    repeat_month = 0
    active_month_users = set()
    for u in patients:
        count_total = len(u.sessionsAsPatient or [])
        count_month = sum(
            1 for s in (u.sessionsAsPatient or [])
            if s.createdAt and s.createdAt.replace(tzinfo=timezone.utc) >= period_start
        )
        if count_total >= 2:
            repeat_all += 1
            if count_month > 0:
                active_month_users.add(u.id)
        if count_month >= 2:
            repeat_month += 1
    repeat_rate = (repeat_all / len(patients) * 100) if patients else 0
    repeat_rate_month = (repeat_month / max(len(active_month_users), 1) * 100)

    # Avg session rating from reviews
    reviews = await db.review.find_many()
    avg_rating = average_rating([r.rating for r in reviews]) if reviews else 4.5

    # Actual vs planned visit length. Only rows that went through the timer have
    # both numbers; pre-timer completed visits are skipped, not counted as zero.
    timed = await db.session.find_many(
        where={
            "status": "COMPLETED",
            "durationMinutes": {"gte": 0},
            "plannedMinutes": {"gte": 1},
            "date": {"gte": datetime.combine(start_day, datetime.min.time())},
        }
    )
    avg_actual, avg_delta, timed_count = summarise_visit_lengths(timed)

    return {
        "totalSessions": total_sessions,
        "monthSessions": total_sessions,
        "completedSessions": completed,
        "cancellationRate": round(cached_total, 1),
        "cancellationChange": round((cached_total - (prev_cancelled / prev_total * 100 if prev_total else 0)), 1),
        "revenueMTD": _fmt_revenue(revenue_mtd),
        "revenueChange": f"{revenue_change:.0f}%",
        "repeatBookingRate": f"{round(repeat_rate):.0f}%",
        "repeatChange": f"{round(repeat_rate - (repeat_rate_month if repeat_all else repeat_rate)):.0f}%",
        "avgSessionRating": f"{avg_rating}",
        "ratingNote": "Above 4.5 target" if avg_rating >= 4.5 else "Below 4.5 target",
        "totalPatients": total_patients,
        "totalTherapists": total_therapists,
        "avgActualMinutes": avg_actual,
        "avgActualVsPlanned": avg_delta,
        "timedVisitCount": timed_count,
    }


@router.get("/analytics/bookings-by-zone")
async def bookings_by_zone(
    dateRange: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    from collections import defaultdict

    areas = await db.servicearea.find_many()
    if not areas:
        sessions = await db.session.find_many()
        city_counts = defaultdict(int)
        for s in sessions:
            city_counts["Unknown"] += 1
        return [{"zone": k, "bookings": v, "isWarning": False} for k, v in city_counts.items()]

    links = await db.therapistservicearea.find_many()
    therapists_by_area: dict = defaultdict(set)
    for link in links:
        therapists_by_area[link.serviceAreaId].add(link.therapistId)

    sessions = await db.session.find_many(where={"date": _analytics_window(dateRange)})
    result = []
    for area in areas:
        therapist_ids = therapists_by_area.get(area.id, set())
        count = sum(1 for s in sessions if s.therapistId in therapist_ids)
        result.append({
            "zone": area.name,
            "bookings": count,
            "isWarning": count < 2,
        })
    return result


@router.get("/analytics/cancellation-rate")
async def cancellation_rate_by_therapist(
    dateRange: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    therapists = await db.therapist.find_many()
    sessions = await db.session.find_many(where={"date": _analytics_window(dateRange)})
    result = []
    for t in therapists:
        own = [s for s in sessions if s.therapistId == t.id]
        total = len(own)
        cancelled = sum(1 for s in own if s.status == "CANCELLED")
        rate = (cancelled / total * 100) if total > 0 else 0
        result.append({
            "therapistId": t.id,
            "therapist": t.name,
            "therapistName": t.name,
            "totalSessions": total,
            "cancelled": cancelled,
            "rate": round(rate, 1),
            "isWarning": rate >= 10,
            "isAmber": 5 <= rate < 10,
        })
    return result


@router.get("/analytics/revenue-trend")
async def revenue_trend(
    months: int = Query(6, ge=1, le=24),
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    from datetime import datetime, timedelta, timezone
    from collections import defaultdict

    now = nepal_now()
    payments = await db.payment.find_many(
        where={"status": {"in": HELD_STATUSES}},
        order={"createdAt": "asc"},
    )

    monthly = defaultdict(float)
    for p in payments:
        key = to_nepal(p.createdAt).strftime("%Y-%m") if p.createdAt else "unknown"
        monthly[key] += net_amount(p)

    month_labels = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    def _fmt_revenue(amount: float) -> str:
        if amount >= 100000:
            return f"Rs {amount / 100000:.1f}L"
        return f"Rs {amount:,.0f}"

    trend = []
    for i in range(months - 1, -1, -1):
        d = now - timedelta(days=i * 30)
        key = d.strftime("%Y-%m")
        label = month_labels[int(key.split("-")[1]) - 1]
        if i == 0:
            label = f"{label} MTD"
        trend.append({
            "month": label,
            "revenue": _fmt_revenue(monthly.get(key, 0)),
        })
    return trend


# ── Sidebar nav badge counts ──


@router.get("/nav-badges")
async def admin_nav_badges(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    pending_leaves = await db.scheduleblockrequest.count(where={"status": "PENDING"})
    # Both need an admin: one to decide, the other to send the money.
    pending_refunds = await db.refund.count(where={"status": {"in": ["PENDING", "PROCESSING"]}})
    pending_verifications = await db.user.count(
        where={"role": "THERAPIST", "status": "PENDING"}
    )
    # Reschedule and decline requests a therapist filed, waiting on admin.
    pending_reschedule_requests = await db.session.count(
        where={"status": {"in": ["RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"]}}
    )
    pending_rate_changes = await db.ratechangerequest.count(where={"status": "PENDING"})
    return {
        "pendingLeaves": pending_leaves,
        "pendingRefunds": pending_refunds,
        "pendingVerifications": pending_verifications,
        "pendingRescheduleRequests": pending_reschedule_requests,
        "pendingRateChanges": pending_rate_changes,
    }
