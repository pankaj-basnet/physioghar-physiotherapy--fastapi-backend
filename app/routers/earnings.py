from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from prisma import Prisma
from prisma.enums import Role, SessionType

from app import get_current_user, get_db, get_therapist_by_user
from app.clock import nepal_today
from app.services.payments.revenue import HELD_STATUSES, fully_refunded_sessions
from app.services.photo_policy import patient_photo_links, profile_photos

router = APIRouter(prefix="/therapist", tags=["Therapist Earnings"])

SESSION_TYPES = {
    "HOME_VISIT": SessionType.HOME_VISIT,
    "HOME VISIT": SessionType.HOME_VISIT,
    "HOME": SessionType.HOME_VISIT,
    "CLINIC": SessionType.CLINIC,
    "CLINIC_VISIT": SessionType.CLINIC,
    "CLINIC VISIT": SessionType.CLINIC,
}


def _month_start(months_back: int = 0) -> datetime:
    first = nepal_today().replace(day=1)
    for _ in range(months_back):
        first = (first - timedelta(days=1)).replace(day=1)
    return datetime.combine(first, datetime.min.time())


def _next_month_start() -> datetime:
    first = nepal_today().replace(day=1)
    return datetime.combine((first + timedelta(days=32)).replace(day=1), datetime.min.time())


def _date_where(
    period: str | None,
    date_from: str | None,
    date_to: str | None,
) -> dict:
    """Bounds for `Session.date`, combining the period tab with the date pickers."""
    start = None
    end = None
    if period == "thisMonth":
        start = _month_start()
        end = _next_month_start()
    elif period == "lastMonth":
        start = _month_start(1)
        end = _month_start()

    if date_from:
        try:
            picked = datetime.strptime(date_from, "%Y-%m-%d")
        except (ValueError, TypeError):
            picked = None
        if picked:
            start = max(start, picked) if start else picked
    if date_to:
        try:
            picked = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
        except (ValueError, TypeError):
            picked = None
        if picked:
            end = min(end, picked) if end else picked

    bounds: dict = {}
    if start:
        bounds["gte"] = start
    if end:
        bounds["lt"] = end
    return bounds


@router.get("/earnings/transactions")
async def get_therapist_transactions(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    skip: int | None = None,
    period: str | None = None,
    dateFrom: str | None = None,
    dateTo: str | None = None,
    type: str | None = None,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.THERAPIST:
        return {
            "transactions": [],
            "total": 0,
            "page": page,
            "limit": limit,
            "summary": {"gross": 0, "completedCount": 0, "totalCount": 0},
        }

    therapist = await get_therapist_by_user(db, current_user.id)
    if not therapist:
        return {
            "transactions": [],
            "total": 0,
            "page": page,
            "limit": limit,
            "summary": {"gross": 0, "completedCount": 0, "totalCount": 0},
        }

    where: dict = {"therapistId": therapist.id}
    date_bounds = _date_where(period, dateFrom, dateTo)
    if date_bounds:
        where["date"] = date_bounds
    if type:
        wanted = SESSION_TYPES.get(type.strip().upper().replace("_", " ")) or SESSION_TYPES.get(
            type.strip().upper()
        )
        if wanted:
            where["type"] = wanted

    offset = skip if skip is not None else (page - 1) * limit
    sessions = await db.session.find_many(
        where=where,
        order={"date": "desc"},
        skip=offset,
        take=limit,
    )
    total = await db.session.count(where=where)

    # The earnings totals must cover the whole filtered history, not just the
    # page on screen, or "all time" would quietly mean "newest 100".
    matching = await db.session.find_many(where=where)
    completed = [s for s in matching if s.status == "COMPLETED"]
    summary = {
        "gross": round(sum(s.fee or 0 for s in completed), 2),
        "completedCount": len(completed),
        "totalCount": len(matching),
    }

    patient_ids = list({s.patientId for s in sessions if s.patientId})
    patients = await db.user.find_many(where={"id": {"in": patient_ids}}) if patient_ids else []
    patient_map = {p.id: p for p in patients}
    photos = await profile_photos(db, patient_ids)

    session_ids = [s.id for s in sessions]
    payments = await db.payment.find_many(where={"sessionId": {"in": session_ids}}) if session_ids else []
    payment_map = {p.sessionId: p for p in payments}

    transactions = []
    for s in sessions:
        payment = payment_map.get(s.id)
        patient = patient_map.get(s.patientId)
        photo, photo_thumb = patient_photo_links(photos.get(s.patientId), s.status)
        transactions.append({
            "id": s.id,
            "patientName": patient.name if patient else "Unknown",
            "patientPhone": patient.phone if patient else "",
            "patientPhoto": photo,
            "patientPhotoThumb": photo_thumb,
            "date": s.date.strftime("%Y-%m-%d") if s.date else "",
            "time": s.time or "",
            "type": s.type,
            "fee": s.fee,
            "status": s.status,
            "paymentMethod": payment.method if payment else "",
            "paymentStatus": payment.status if payment else "PENDING",
        })

    return {
        "transactions": transactions,
        "total": total,
        "page": page,
        "limit": limit,
        "summary": summary,
    }


@router.get("/earnings/payouts", deprecated=True)
async def get_therapist_payouts(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Deprecated: a monthly list derived from completed sessions, not real payouts.

    It stays for released apps. New clients use `GET /therapist/earnings/summary`
    and `GET /therapist/payouts` (see `docs/earnings_payouts.md`).
    """
    if current_user.role != Role.THERAPIST:
        return {"payouts": [], "total": 0, "page": page, "limit": limit}

    therapist = await get_therapist_by_user(db, current_user.id)
    if not therapist:
        return {"payouts": [], "total": 0, "page": page, "limit": limit}

    completed_sessions = await db.session.find_many(
        where={"therapistId": therapist.id, "status": "COMPLETED"},
        order={"date": "desc"},
    )
    # A visit whose money all went back to the patient earns the therapist nothing.
    completed_ids = [s.id for s in completed_sessions]
    session_payments = (
        await db.payment.find_many(
            where={"sessionId": {"in": completed_ids}, "status": {"in": ["REFUNDED", *HELD_STATUSES]}}
        )
        if completed_ids
        else []
    )
    refunded = fully_refunded_sessions(session_payments or [])
    completed_sessions = [s for s in completed_sessions if s.id not in refunded]

    from collections import defaultdict
    monthly = defaultdict(lambda: {"earnings": 0.0, "sessions": 0})
    for s in completed_sessions:
        key = s.date.strftime("%Y-%m") if s.date else "unknown"
        monthly[key]["earnings"] += s.fee
        monthly[key]["sessions"] += 1

    all_payouts = [
        {
            "id": f"payout-{month}",
            "month": month,
            "earnings": round(data["earnings"], 2),
            "sessions": data["sessions"],
            "status": "Completed" if month < nepal_today().strftime("%Y-%m") else "Pending",
            "paidAt": f"{month}-28",
        }
        for month, data in sorted(monthly.items(), reverse=True)
    ]

    skip = (page - 1) * limit
    paged = all_payouts[skip:skip + limit]
    return {"payouts": paged, "total": len(all_payouts), "page": page, "limit": limit}
