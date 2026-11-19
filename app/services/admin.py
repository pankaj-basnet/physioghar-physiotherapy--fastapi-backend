from datetime import date, datetime, timedelta, timezone

from prisma import Prisma

from app.clock import (
    is_no_response,
    nepal_midnight_utc,
    nepal_now,
    nepal_today,
    to_nepal,
)
from app.media import first_photo_url, thumb_url
from app.services.phone import phone_columns, set_user_phone
from app.services.payout_retention import prepare_therapist_deletion
from app.services.session_completion import completion_fields
from app.services.payments.revenue import HELD_STATUSES, net_amount
from app.services.patient import generate_referral_code
from app.services.points import (
    award_referral_for_verified_therapist,
    reverse_referral_for_referee,
)


STATUS_MAP = {
    "APPROVED": "Verified",
    "PENDING": "Under review",
    "REJECTED": "Suspended",
}

STATUS_REVERSE_MAP = {v: k for k, v in STATUS_MAP.items()}


def _document_payload(v) -> dict:
    return {
        "id": v.id,
        "documentType": v.documentType,
        "documentUrl": v.documentUrl,
        "fileName": v.fileName,
        "fileSize": v.fileSize,
        "status": v.status,
        "note": getattr(v, "note", None),
    }


async def get_admin_therapists(
    db: Prisma,
    *,
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    specialty: str | None = None,
    status: str | None = None,
    city: str | None = None,
    sort_by: str | None = None,
    sort_order: str = "asc",
):
    where: dict = {"role": "THERAPIST"}

    if search:
        where["OR"] = [
            {"name": {"contains": search, "mode": "insensitive"}},
            {"email": {"contains": search, "mode": "insensitive"}},
            {"phone": {"contains": search, "mode": "insensitive"}},
        ]

    if specialty:
        where["therapist"] = {"specialty": {"contains": specialty, "mode": "insensitive"}}

    if city:
        where["city"] = {"contains": city, "mode": "insensitive"}

    if status:
        db_status = STATUS_REVERSE_MAP.get(status)
        if db_status:
            where["status"] = db_status

    needs_post_sort = sort_by in ("sessions", "status")

    order: dict = {"createdAt": "desc"}
    if not needs_post_sort:
        if sort_by == "name":
            order = {"name": sort_order}
        elif sort_by == "city":
            order = {"city": sort_order}
        elif sort_by == "specialty":
            order = {"therapist": {"specialty": sort_order}}
        elif sort_by == "rating":
            order = {"therapist": {"rating": sort_order}}
        elif sort_by == "joined":
            order = {"createdAt": sort_order}

    total = await db.user.count(where=where)

    users = await db.user.find_many(
        where=where,
        include={
            "therapist": {"include": {"verifications": True, "clinic": True}}
        },
        skip=None if needs_post_sort else skip,
        take=None if needs_post_sort else limit,
        order=order,
    )

    items = []
    for u in users:
        t = u.therapist
        sessions = 0
        if t:
            sessions = await db.session.count(where={"therapistId": t.id})

        items.append({
            "id": t.id if t else u.id,
            "name": u.name,
            "city": t.city if t else (u.city or ""),
            "specialty": t.specialty if t else (u.specialty or ""),
            "rating": t.rating if t else 0.0,
            "sessions": sessions,
            "status": STATUS_MAP.get(u.status, u.status),
            "joined": u.createdAt.strftime("%Y-%m-%d") if u.createdAt else "",
            "isActive": u.status == "APPROVED",
            "phone": u.phone,
            "email": u.email,
            "gender": t.gender if t else None,
            "price": t.price if t else None,
            "experience": t.experience if t else None,
            "bio": t.bio if t else None,
            "mediaUrls": t.mediaUrls if t else None,
            # The profile photo itself, so the list does not guess one out of
            # mediaUrls (where a licence scan can come first).
            "photo": first_photo_url(t.mediaUrls) if t and isinstance(t.mediaUrls, str) else None,
            "photoThumb": thumb_url(first_photo_url(t.mediaUrls)) if t and isinstance(t.mediaUrls, str) else None,
            "documents": [
                _document_payload(v) for v in (t.verifications if t else [])
            ],
            "listingType": (getattr(t, "listingType", None) or "BOOKABLE") if t else "BOOKABLE",
            "clinicId": getattr(t, "clinicId", None) if t else None,
            "clinicName": (t.clinic.name if t and getattr(t, "clinic", None) else None),
            "latitude": getattr(t, "latitude", None) if t else None,
            "longitude": getattr(t, "longitude", None) if t else None,
            "serviceRadiusKm": getattr(t, "serviceRadiusKm", None) if t else None,
        })

    if needs_post_sort:
        reverse = sort_order == "desc"
        items.sort(key=lambda x: x[sort_by] if sort_by else "", reverse=reverse)
        items = items[skip:skip + limit]

    return items, total


async def resolve_therapist_user(db: Prisma, key: str):
    """Resolve the therapist + user rows from either a therapist id or a user id.

    The admin therapist list is keyed by user id for therapists that have not yet
    been assigned a profile, so detail/toggle/delete lookups must accept both.
    """
    t = await db.therapist.find_unique(where={"id": key})
    if not t:
        t = await db.therapist.find_unique(where={"userId": key})
    if t:
        u = await db.user.find_unique(where={"id": t.userId})
        return t, u
    u = await db.user.find_unique(where={"id": key})
    if u and u.role == "THERAPIST":
        return None, u
    return None, None


async def get_admin_therapist(db: Prisma, key: str):
    t, u = await resolve_therapist_user(db, key)
    if not u:
        return None

    if t:
        verifications = await db.verification.find_many(
            where={"therapistId": t.id},
            order={"createdAt": "desc"},
        )
        sessions = await db.session.count(where={"therapistId": t.id})
    else:
        verifications = []
        sessions = 0

    clinic = None
    if t and getattr(t, "clinicId", None):
        clinic = await db.clinic.find_unique(where={"id": t.clinicId})

    return {
        "id": t.id if t else u.id,
        "name": u.name,
        "city": t.city if t else (u.city or ""),
        "specialty": t.specialty if t else (u.specialty or ""),
        "rating": t.rating if t else 0.0,
        "sessions": sessions,
        "status": STATUS_MAP.get(u.status, u.status),
        "joined": u.createdAt.strftime("%Y-%m-%d") if u.createdAt else "",
        "isActive": u.status == "APPROVED",
        "phone": u.phone,
        "email": u.email,
        "gender": t.gender if t else None,
        "price": t.price if t else None,
        "experience": t.experience if t else None,
        "bio": t.bio if t else None,
        "mediaUrls": t.mediaUrls if t else None,
        "documents": [_document_payload(v) for v in verifications],
        "listingType": (getattr(t, "listingType", None) or "BOOKABLE") if t else "BOOKABLE",
        "clinicId": getattr(t, "clinicId", None) if t else None,
        "clinicName": clinic.name if clinic else None,
        "latitude": getattr(t, "latitude", None) if t else None,
        "longitude": getattr(t, "longitude", None) if t else None,
        "serviceRadiusKm": getattr(t, "serviceRadiusKm", None) if t else None,
    }


async def update_admin_therapist(db: Prisma, key: str, data: dict):
    t, u = await resolve_therapist_user(db, key)
    if not u:
        return None

    therapist_fields = {}
    user_fields = {}

    for field in ("name", "city", "specialty", "gender", "bio"):
        if field in data and data[field] is not None:
            therapist_fields[field] = data[field]

    if "price" in data and data["price"] is not None:
        therapist_fields["price"] = float(data["price"])
    if "experience" in data and data["experience"] is not None:
        therapist_fields["experience"] = int(data["experience"])
    # Coverage and listing. Passed straight through: this route is already
    # admin-gated, so there is no per-field authorisation to repeat here.
    for field in (
        "clinicId",
        "latitude",
        "longitude",
        "serviceRadiusKm",
    ):
        if field in data and data[field] is not None:
            therapist_fields[field] = data[field]

    if data.get("listingType") is not None:
        if data["listingType"] not in ("BOOKABLE", "INFO_ONLY"):
            raise ValueError("listingType must be BOOKABLE or INFO_ONLY")
        therapist_fields["listingType"] = data["listingType"]

    if "email" in data:
        user_fields["email"] = data["email"]
    if "status" in data:
        db_status = STATUS_REVERSE_MAP.get(data["status"])
        if db_status:
            user_fields["status"] = db_status
    if "isActive" in data:
        user_fields["status"] = "APPROVED" if data["isActive"] else "REJECTED"

    if therapist_fields and t:
        await db.therapist.update(where={"id": t.id}, data=therapist_fields)
    if user_fields:
        await db.user.update(where={"id": u.id}, data=user_fields)
        if user_fields.get("status") == "REJECTED":
            await reverse_referral_for_referee(db, u.id, "Referred therapist suspended")
        elif user_fields.get("status") == "APPROVED":
            await award_referral_for_verified_therapist(db, u.id)
        if t and "status" in user_fields:
            app_status = "APPROVED" if user_fields["status"] == "APPROVED" else "REJECTED"
            await db.therapist.update(where={"id": t.id}, data={"applicationStatus": app_status})
    if "phone" in data:
        await set_user_phone(db, u.id, data["phone"], allow_clear=True)

    return await get_admin_therapist(db, u.id)


async def approve_admin_therapist(db: Prisma, key: str) -> dict | None:
    """Approve a therapist: flip the user to APPROVED, mark any pending
    verification documents as Verified, and advance the application status
    so the frontend routes them to the dashboard instead of onboarding."""
    t, u = await resolve_therapist_user(db, key)
    if not u:
        return None
    await db.user.update(where={"id": u.id}, data={"status": "APPROVED"})
    if t:
        await db.verification.update_many(
            where={"therapistId": t.id, "status": "Pending review"},
            data={"status": "Verified"},
        )
        await db.therapist.update(
            where={"id": t.id},
            data={"applicationStatus": "APPROVED"},
        )
    await award_referral_for_verified_therapist(db, u.id)
    return await get_admin_therapist(db, u.id)


async def reject_admin_therapist(db: Prisma, key: str, note: str = "") -> dict | None:
    """Reject a therapist: flip the user to REJECTED, mark pending verification
    documents as Rejected with the admin's note (shown to the therapist and in
    the admin detail view), and advance the application status so the frontend
    shows the rejection screen instead of onboarding."""
    t, u = await resolve_therapist_user(db, key)
    if not u:
        return None
    await db.user.update(where={"id": u.id}, data={"status": "REJECTED"})
    await reverse_referral_for_referee(db, u.id, "Referred therapist rejected")
    if t:
        update_data: dict = {"status": "Rejected"}
        if note:
            update_data["note"] = note
        await db.verification.update_many(
            where={"therapistId": t.id, "status": "Pending review"},
            data=update_data,
        )
        await db.therapist.update(
            where={"id": t.id},
            data={"applicationStatus": "REJECTED"},
        )
    return await get_admin_therapist(db, u.id)


async def delete_admin_therapist(db: Prisma, key: str):
    t, u = await resolve_therapist_user(db, key)
    if not u:
        return False
    if t:
        await prepare_therapist_deletion(db, t.id)
        await db.therapist.delete(where={"id": t.id})
    await db.user.delete(where={"id": u.id})
    return True


async def get_admin_patients(
    db: Prisma,
    *,
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    city: str | None = None,
    therapist_id: str | None = None,
    sort_by: str | None = None,
    sort_order: str = "asc",
):
    where: dict = {"role": "PATIENT"}

    if search:
        where["OR"] = [
            {"name": {"contains": search, "mode": "insensitive"}},
            {"email": {"contains": search, "mode": "insensitive"}},
            {"phone": {"contains": search, "mode": "insensitive"}},
        ]

    if city:
        where["city"] = {"contains": city, "mode": "insensitive"}

    if status == "Active":
        where["status"] = "APPROVED"
    elif status == "Inactive":
        where["status"] = "REJECTED"

    if date_from:
        from datetime import datetime as dt
        try:
            parsed = dt.strptime(date_from, "%Y-%m-%d")
            where.setdefault("createdAt", {})["gte"] = parsed
        except ValueError:
            pass

    if date_to:
        from datetime import datetime as dt
        try:
            parsed = dt.strptime(date_to, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            where.setdefault("createdAt", {})["lte"] = parsed
        except ValueError:
            pass

    needs_post_sort = sort_by in ("city", "sessions", "therapist", "isActive")

    order: dict = {"createdAt": "desc"}
    if not needs_post_sort:
        if sort_by == "name":
            order = {"name": sort_order}
        elif sort_by == "joined":
            order = {"createdAt": sort_order}

    total = await db.user.count(where=where)

    users = await db.user.find_many(
        where=where,
        skip=None if needs_post_sort else skip,
        take=None if needs_post_sort else limit,
        order=order,
    )

    items = []
    for u in users:
        sessions_raw = await db.session.find_many(
            where={"patientId": u.id},
            include={"therapist": True},
        )
        session_count = len(sessions_raw)

        therapist_name = ""
        therapist_id_val = ""
        if sessions_raw:
            last_session = max(sessions_raw, key=lambda s: s.date if s.date else s.createdAt)
            if last_session.therapist:
                therapist_name = last_session.therapist.name
                therapist_id_val = last_session.therapist.id

        if therapist_id and therapist_id_val != therapist_id:
            continue

        items.append({
            "id": u.id,
            "name": u.name,
            "city": u.city or "",
            "sessions": session_count,
            "therapist": therapist_name,
            "therapistId": therapist_id_val,
            "joined": u.createdAt.strftime("%Y-%m-%d") if u.createdAt else "",
            "isActive": u.status == "APPROVED",
            "phone": u.phone,
            "email": u.email,
        })

    if therapist_id:
        total = len(items)

    if needs_post_sort:
        reverse = sort_order == "desc"
        items.sort(key=lambda x: x[sort_by] if sort_by else "", reverse=reverse)
        items = items[skip:skip + limit]

    return items, total


async def get_admin_patient(db: Prisma, patient_id: str):
    u = await db.user.find_unique(where={"id": patient_id})
    if not u or u.role != "PATIENT":
        return None

    profile = await db.patientprofile.find_unique(where={"userId": u.id})

    sessions_raw = await db.session.find_many(
        where={"patientId": u.id},
        include={"therapist": True},
    )
    session_count = len(sessions_raw)

    therapist_name = ""
    therapist_id_val = ""
    if sessions_raw:
        last_session = max(sessions_raw, key=lambda s: s.date if s.date else s.createdAt)
        if last_session.therapist:
            therapist_name = last_session.therapist.name
            therapist_id_val = last_session.therapist.id

    dob_iso = None
    age = None
    if profile and profile.dob:
        dob_iso = profile.dob.strftime("%Y-%m-%d")
        today = nepal_today()
        age = today.year - profile.dob.year - (
            (today.month, today.day) < (profile.dob.month, profile.dob.day)
        )

    return {
        "id": u.id,
        "name": u.name,
        "city": u.city or (profile.city if profile else ""),
        "sessions": session_count,
        "therapist": therapist_name,
        "therapistId": therapist_id_val,
        "joined": u.createdAt.strftime("%Y-%m-%d") if u.createdAt else "",
        "isActive": u.status == "APPROVED",
        "phone": getattr(u, "phone", None),
        "email": getattr(u, "email", None),
        "photo": profile.photo if profile else None,
        "address": profile.address if profile else None,
        "history": profile.history if profile else None,
        "dob": dob_iso,
        "age": age,
        "gender": getattr(profile, "gender", None) if profile else None,
        "condition": getattr(u, "condition", None),
        "emergencyName": profile.emergencyName if profile else None,
        "emergencyRelation": profile.emergencyRelation if profile else None,
        "emergencyPhone": profile.emergencyPhone if profile else None,
        "notifEmail": profile.notifEmail if profile else None,
        "notifSms": profile.notifSms if profile else None,
    }


async def update_admin_patient(db: Prisma, patient_id: str, data: dict):
    u = await db.user.find_unique(where={"id": patient_id})
    if not u or u.role != "PATIENT":
        return None

    user_fields = {}
    if "name" in data and data["name"] is not None:
        user_fields["name"] = data["name"]
    if "city" in data and data["city"] is not None:
        user_fields["city"] = data["city"]
    if "email" in data:
        user_fields["email"] = data["email"]
    if "condition" in data:
        user_fields["condition"] = data["condition"]
    if "isActive" in data:
        user_fields["status"] = "APPROVED" if data["isActive"] else "REJECTED"

    if user_fields:
        u = await db.user.update(where={"id": patient_id}, data=user_fields)
        if user_fields.get("status") == "REJECTED":
            await reverse_referral_for_referee(db, patient_id, "Referred patient suspended")
    if "phone" in data:
        u = await set_user_phone(db, patient_id, data["phone"], allow_clear=True)

    profile = await db.patientprofile.find_unique(where={"userId": u.id})

    profile_fields = {}
    for key in ("address", "history", "gender", "emergencyName",
                "emergencyRelation", "emergencyPhone", "notifEmail", "notifSms"):
        if key in data:
            profile_fields[key] = data[key]
    if "dob" in data:
        dob = data["dob"]
        profile_fields["dob"] = (
            datetime.fromisoformat(dob) if dob else None
        )

    if profile_fields:
        if profile:
            await db.patientprofile.update(where={"userId": u.id}, data=profile_fields)
        else:
            await db.patientprofile.create(
                data={
                    "userId": u.id,
                    "name": u.name or "Patient",
                    "phone": u.phone or "",
                    "city": u.city or "Kathmandu",
                    **profile_fields,
                }
            )

    return await get_admin_patient(db, patient_id)


async def delete_admin_patient(db: Prisma, patient_id: str):
    u = await db.user.find_unique(where={"id": patient_id})
    if not u or u.role != "PATIENT":
        return False
    await db.user.delete(where={"id": patient_id})
    return True


async def get_admin_dashboard_stats(db: Prisma) -> dict:
    today = nepal_today()
    monday = today - timedelta(days=today.weekday())
    # Visit dates are stored as the day itself, at midnight.
    week_start = datetime(monday.year, monday.month, monday.day)

    total_therapists = await db.user.count(where={"role": "THERAPIST"})
    total_patients = await db.user.count(where={"role": "PATIENT"})
    sessions_this_week = await db.session.count(
        where={"date": {"gte": week_start.replace(tzinfo=None)}}
    )
    pending_verifications = await db.user.count(
        where={"role": "THERAPIST", "status": "PENDING"}
    )

    return {
        "total_therapists": total_therapists,
        "total_patients": total_patients,
        "sessions_this_week": sessions_this_week,
        "pending_verifications": pending_verifications,
    }


async def get_admin_earnings(db: Prisma) -> dict:
    month_start = nepal_midnight_utc(nepal_today().replace(day=1))

    payments = await db.payment.find_many(
        where={
            "status": {"in": HELD_STATUSES},
            "createdAt": {"gte": month_start.replace(tzinfo=None)},
        }
    )
    # The platform's own money is the platform fee on each payment. Summing
    # the whole amount reported therapists' session fees (and, before amounts
    # were held in rupees, other currencies) as platform earnings.
    total = sum(float(getattr(p, "platformFee", None) or 0) for p in payments)

    return {
        "platform_earnings": total,
        "description": "Platform fees collected this month",
    }


async def get_admin_earnings_trend(db: Prisma) -> dict:
    """Daily (14d), weekly (8w) and monthly (6m) earnings buckets from completed payments."""
    from collections import defaultdict

    now = nepal_now()
    payments = await db.payment.find_many(
        where={"status": {"in": HELD_STATUSES}},
        order={"createdAt": "asc"},
    )

    month_labels = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    # ── Daily: last 14 calendar days ────────────────────────────────────────
    daily = defaultdict(float)
    for p in payments:
        if p.createdAt:
            daily[to_nepal(p.createdAt).date().isoformat()] += net_amount(p)
    daily_points = []
    for i in range(13, -1, -1):
        day = (now - timedelta(days=i)).date()
        daily_points.append({
            "label": day.strftime("%d %b"),
            "amount": round(daily.get(day.isoformat(), 0.0), 2),
        })

    # ── Weekly: last 8 ISO weeks (Mon–Sun) ─────────────────────────────────
    today = now.date()
    monday = today - timedelta(days=today.weekday())
    weekly_points = []
    for i in range(7, -1, -1):
        start = monday - timedelta(weeks=i)
        end = start + timedelta(days=7)
        total = sum(
            net_amount(p)
            for p in payments
            if p.createdAt and start <= to_nepal(p.createdAt).date() < end
        )
        weekly_points.append({"label": start.strftime("%d %b"), "amount": round(total, 2)})

    # ── Monthly: last 6 months ──────────────────────────────────────────────
    monthly = defaultdict(float)
    for p in payments:
        if p.createdAt:
            monthly[to_nepal(p.createdAt).strftime("%Y-%m")] += net_amount(p)
    monthly_points = []
    for i in range(5, -1, -1):
        d = now.replace(day=1) - timedelta(days=i * 31)
        key = d.strftime("%Y-%m")
        monthly_points.append({
            "label": month_labels[d.month - 1],
            "amount": round(monthly.get(key, 0.0), 2),
        })

    return {"daily": daily_points, "weekly": weekly_points, "monthly": monthly_points}


async def get_admin_recent_activity(db: Prisma, limit: int = 10) -> list[dict]:
    sessions = await db.session.find_many(
        order={"createdAt": "desc"},
        take=limit,
        include={"therapist": True, "patient": True},
    )

    activities = []
    for s in sessions:
        status_map = {
            "SCHEDULED": "booked",
            "COMPLETED": "completed",
            "CANCELLED": "cancelled",
            "RESCHEDULE_REQUESTED": "rescheduled",
        }
        activities.append({
            "id": s.id,
            "patient_name": s.patient.name if s.patient else "Unknown",
            "therapist_name": s.therapist.name if s.therapist else "Unknown",
            "type": status_map.get(s.status, s.status.lower()),
            "timestamp": s.createdAt.isoformat(),
        })

    return activities


SESSION_STATUS_MAP = {
    "SCHEDULED": "Confirmed",
    "IN_PROGRESS": "In progress",
    "COMPLETED": "Confirmed",
    "CANCELLED": "Cancelled",
    "RESCHEDULE_REQUESTED": "Rescheduled",
    "DECLINE_REQUESTED": "Cancelled",
}

SESSION_TYPE_MAP = {
    "HOME_VISIT": "Home Visit",
    "CLINIC": "Clinic Visit",
}


async def get_admin_bookings(
    db: Prisma,
    *,
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status: str | None = None,
    patient_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    sort_by: str | None = None,
    sort_order: str = "desc",
):
    where: dict = {}

    if patient_id:
        where["patientId"] = patient_id

    if search and search.lower().startswith("bk-"):
        where["id"] = {"endsWith": search[3:].lower(), "mode": "insensitive"}
    elif search:
        where["OR"] = [
            {"id": {"contains": search, "mode": "insensitive"}},
            {"patient": {"name": {"contains": search, "mode": "insensitive"}}},
            {"therapist": {"name": {"contains": search, "mode": "insensitive"}}},
        ]

    if status:
        db_statuses = []
        for db_status, display in SESSION_STATUS_MAP.items():
            if display == status:
                db_statuses.append(db_status)
        if db_statuses:
            where["status"] = {"in": db_statuses}

    if date_from:
        from datetime import datetime as dt
        try:
            parsed = dt.strptime(date_from, "%Y-%m-%d")
            where.setdefault("date", {})["gte"] = parsed
        except ValueError:
            pass

    if date_to:
        from datetime import datetime as dt
        try:
            parsed = dt.strptime(date_to, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            where.setdefault("date", {})["lte"] = parsed
        except ValueError:
            pass

    needs_post_sort = sort_by in ("patient", "therapist", "sessionType", "paymentStatus")

    order: dict | list = [{"date": sort_order}, {"time": "asc"}]
    if not needs_post_sort:
        if sort_by == "date":
            order = [{"date": sort_order}, {"time": "asc"}]
        elif sort_by == "originalTime":
            order = {"time": sort_order}
        elif sort_by == "status":
            order = {"status": sort_order}

    total = await db.session.count(where=where)

    sessions = await db.session.find_many(
        where=where,
        skip=None if needs_post_sort else skip,
        take=None if needs_post_sort else limit,
        order=order,
        include={"therapist": True, "patient": True},
    )

    payment_map: dict[str, dict] = {}
    session_ids = [s.id for s in sessions]
    if session_ids:
        payments = await db.payment.find_many(
            where={"sessionId": {"in": session_ids}},
        )
        for p in payments:
            payment_map[p.sessionId] = {
                "status": p.status,
                "method": p.method or "",
            }

    items = []
    for s in sessions:
        therapist = s.therapist
        patient = s.patient
        therapy_user = None
        if therapist:
            therapy_user = await db.user.find_unique(where={"id": therapist.userId}) if hasattr(therapist, "userId") else None

        payment = payment_map.get(s.id, {})

        items.append({
            "id": s.id,
            "patient": patient.name if patient else "",
            "patientId": s.patientId,
            "patientPhone": (patient.phone or "") if patient else "",
            "therapist": therapy_user.name if therapy_user else "",
            "therapistId": s.therapistId,
            "therapistPhone": (therapy_user.phone or "") if therapy_user else "",
            "date": s.date.strftime("%Y-%m-%d") if s.date else "",
            "originalTime": s.time or "",
            "sessionType": SESSION_TYPE_MAP.get(s.type, s.type),
            "status": SESSION_STATUS_MAP.get(s.status, s.status),
            "paymentStatus": payment.get("status", ""),
            "paymentMethod": payment.get("method", ""),
            "rawStatus": s.status,
            "outsideServiceArea": bool(getattr(s, "outsideServiceArea", False)),
            "noResponse": is_no_response(s),
            **completion_fields(s),
        })

    if needs_post_sort:
        reverse = sort_order == "desc"
        items.sort(key=lambda x: x.get(sort_by, "") or "", reverse=reverse)
        items = items[skip:skip + limit]

    return items, total


# ── Running visits ──


def summarise_visit_lengths(sessions) -> tuple[int, int, int]:
    """Mean actual minutes, mean (actual − planned), and the sample size.

    Only completed visits that went through the timer carry both numbers;
    pre-timer rows have no duration and are skipped rather than counted as
    zero-minute visits. A positive delta means visits run past their slot.
    """
    durations = [
        s.durationMinutes
        for s in sessions
        if getattr(s, "durationMinutes", None) is not None
    ]
    deltas = [
        s.durationMinutes - (getattr(s, "plannedMinutes", None) or 60)
        for s in sessions
        if getattr(s, "durationMinutes", None) is not None
    ]
    avg_actual = round(sum(durations) / len(durations)) if durations else 0
    avg_delta = round(sum(deltas) / len(deltas)) if deltas else 0
    return avg_actual, avg_delta, len(durations)


async def get_admin_running_visits(db: Prisma):
    """Every visit whose clock is running, worst overrun first.

    Reads the same row the therapist's timer owns. The elapsed value is a
    snapshot for sorting and for an admin whose browser tab has been asleep;
    the frontend also ticks locally from `startedAt`.
    """
    from app.models.admin import AdminRunningVisitData

    sessions = await db.session.find_many(
        where={"status": "IN_PROGRESS"},
        order={"startedAt": "asc"},
        include={"therapist": {"include": {"user": True}}, "patient": True},
    )

    now = datetime.now(timezone.utc)
    items: list[AdminRunningVisitData] = []
    for s in sessions:
        started = getattr(s, "startedAt", None)
        started_at = None
        elapsed: int | None = None
        if started is not None:
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            started_at = started.isoformat()
            elapsed = max(0, int((now - started).total_seconds() // 60))

        planned = getattr(s, "plannedMinutes", None) or 60
        therapist = getattr(s, "therapist", None)
        therapist_user = getattr(therapist, "user", None) if therapist else None
        patient = getattr(s, "patient", None)
        date = getattr(s, "date", None)
        session_type = str(getattr(s, "type", "") or "").rsplit(".", 1)[-1]

        items.append(
            AdminRunningVisitData(
                id=s.id,
                patient=getattr(patient, "name", "") or "",
                patient_id=getattr(s, "patientId", "") or "",
                patient_phone=getattr(patient, "phone", "") or "",
                therapist=getattr(therapist, "name", "") or "",
                therapist_id=getattr(s, "therapistId", "") or "",
                therapist_phone=getattr(therapist_user, "phone", "") or "",
                date=date.strftime("%Y-%m-%d") if date else "",
                time=getattr(s, "time", "") or "",
                session_type=SESSION_TYPE_MAP.get(session_type, session_type),
                started_at=started_at,
                elapsed_minutes=elapsed,
                planned_minutes=planned,
                overrun_minutes=max(0, (elapsed or 0) - planned),
            )
        )

    items.sort(key=lambda i: i.overrun_minutes, reverse=True)
    return items


# ── Performance ──

PERFORMANCE_STATUS_MAP = {
    "Good standing": "APPROVED",
    "Needs review": "PENDING",
    "Under probation": "REJECTED",
    "Escalated": "REJECTED",
    "Resolved": "APPROVED",
    "Removed": "REJECTED",
}


async def get_admin_performance(
    db: Prisma,
    *,
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    status: str | None = None,
    min_rating: float | None = None,
    sort_by: str | None = None,
    sort_order: str = "asc",
):
    where: dict = {"role": "THERAPIST"}

    if search:
        where["OR"] = [
            {"name": {"contains": search, "mode": "insensitive"}},
            {"email": {"contains": search, "mode": "insensitive"}},
        ]

    needs_post_sort = sort_by in ("sessions", "reviews", "trend", "linkedComplaints", "status", "avgRating")

    order: dict = {"name": sort_order}
    if not needs_post_sort:
        if sort_by == "name":
            order = {"name": sort_order}

    total = await db.user.count(where=where)

    users = await db.user.find_many(
        where=where,
        include={"therapist": True},
        skip=None if needs_post_sort else skip,
        take=None if needs_post_sort else limit,
        order=order,
    )

    items = []
    for u in users:
        t = u.therapist
        sessions = 0
        reviews_count = 0
        avg_rating = 0.0
        trend = 0.0
        linked_complaints = 0

        if t:
            db_sessions = await db.session.count(where={"therapistId": t.id})
            db_reviews_count = await db.review.count(where={"therapistId": t.id})
            avg_rating = t.rating

            completed_sessions = await db.session.count(
                where={"therapistId": t.id, "status": "COMPLETED"}
            )
            if completed_sessions > 0:
                trend = round((db_sessions - completed_sessions) / max(completed_sessions, 1), 1)

            db_linked_complaints = await db.complaint.count(
                where={"againstId": t.id}
            )

            sessions = t.sessionsOverride if t.sessionsOverride is not None else db_sessions
            reviews_count = t.reviewsOverride if t.reviewsOverride is not None else db_reviews_count
            trend = t.trendOverride if t.trendOverride is not None else trend
            linked_complaints = t.linkedComplaintsOverride if t.linkedComplaintsOverride is not None else db_linked_complaints

        perf_status = _derive_performance_status(avg_rating, linked_complaints, u.status)

        if t and t.statusOverride is not None:
            perf_status = t.statusOverride

        if status and perf_status != status:
            continue
        if min_rating is not None and avg_rating < min_rating:
            continue

        items.append({
            "id": t.id if t else u.id,
            "name": u.name,
            "avgRating": avg_rating,
            "sessions": sessions,
            "reviews": reviews_count,
            "trend": trend,
            "linkedComplaints": linked_complaints,
            "status": perf_status,
        })

    if needs_post_sort:
        reverse = sort_order == "desc"
        items.sort(key=lambda x: x.get(sort_by, "") or "", reverse=reverse)
        total = len(items)
        items = items[skip:skip + limit]

    return items, total


def _derive_performance_status(avg_rating: float, linked_complaints: int, user_status: str) -> str:
    if linked_complaints >= 3:
        return "Under probation"
    if avg_rating < 4.0:
        return "Under probation"
    if avg_rating < 4.5 or linked_complaints > 0:
        return "Needs review"
    return "Good standing"


async def get_admin_performance_detail(db: Prisma, therapist_id: str):
    t = await db.therapist.find_unique(where={"id": therapist_id})
    if not t:
        return None
    u = await db.user.find_unique(where={"id": t.userId})
    if not u:
        return None

    db_sessions = await db.session.count(where={"therapistId": t.id})
    db_reviews_count = await db.review.count(where={"therapistId": t.id})
    db_linked_complaints = await db.complaint.count(where={"againstId": t.id})

    completed_sessions = await db.session.count(
        where={"therapistId": t.id, "status": "COMPLETED"}
    )
    trend = 0.0
    if completed_sessions > 0:
        trend = round((db_sessions - completed_sessions) / max(completed_sessions, 1), 1)

    sessions = t.sessionsOverride if t.sessionsOverride is not None else db_sessions
    reviews_count = t.reviewsOverride if t.reviewsOverride is not None else db_reviews_count
    trend = t.trendOverride if t.trendOverride is not None else trend
    linked_complaints = t.linkedComplaintsOverride if t.linkedComplaintsOverride is not None else db_linked_complaints

    perf_status = _derive_performance_status(t.rating, linked_complaints, u.status)
    if t.statusOverride is not None:
        perf_status = t.statusOverride

    return {
        "id": t.id,
        "name": u.name,
        "avgRating": t.rating,
        "sessions": sessions,
        "reviews": reviews_count,
        "trend": trend,
        "linkedComplaints": linked_complaints,
        "status": perf_status,
    }


async def update_admin_performance(db: Prisma, therapist_id: str, data: dict):
    t = await db.therapist.find_unique(where={"id": therapist_id})
    if not t:
        return None

    therapist_fields = {}
    user_fields = {}

    if "name" in data and data["name"] is not None:
        user_fields["name"] = data["name"]
        therapist_fields["name"] = data["name"]
    if "avgRating" in data and data["avgRating"] is not None:
        therapist_fields["rating"] = data["avgRating"]
    if "sessions" in data and data["sessions"] is not None:
        therapist_fields["sessionsOverride"] = data["sessions"]
    if "reviews" in data and data["reviews"] is not None:
        therapist_fields["reviewsOverride"] = data["reviews"]
    if "trend" in data and data["trend"] is not None:
        therapist_fields["trendOverride"] = data["trend"]
    if "linkedComplaints" in data and data["linkedComplaints"] is not None:
        therapist_fields["linkedComplaintsOverride"] = data["linkedComplaints"]
    if "status" in data and data["status"] is not None:
        therapist_fields["statusOverride"] = data["status"]
        db_status = PERFORMANCE_STATUS_MAP.get(data["status"])
        if db_status:
            user_fields["status"] = db_status

    if therapist_fields:
        await db.therapist.update(where={"id": therapist_id}, data=therapist_fields)
    if user_fields:
        await db.user.update(where={"id": t.userId}, data=user_fields)
        if user_fields.get("status") == "REJECTED":
            await reverse_referral_for_referee(db, t.userId, "Referred therapist suspended")

    return await get_admin_performance_detail(db, therapist_id)


async def resolve_therapist(db: Prisma, therapist_id: str):
    t = await db.therapist.find_unique(where={"id": therapist_id})
    if not t:
        return None

    await db.user.update(
        where={"id": t.userId},
        data={"status": "APPROVED"},
    )
    await db.therapist.update(
        where={"id": therapist_id},
        data={"statusOverride": None, "applicationStatus": "APPROVED"},
    )
    await award_referral_for_verified_therapist(db, t.userId)

    return await get_admin_performance_detail(db, therapist_id)


async def schedule_review(db: Prisma, therapist_id: str, data: dict):
    t = await db.therapist.find_unique(where={"id": therapist_id})
    if not t:
        return None

    return {
        "success": True,
        "message": f"Review scheduled for {data.get('date', 'TBD')}",
        "therapistId": therapist_id,
        "date": data.get("date"),
        "adminId": data.get("adminId"),
        "notes": data.get("notes", ""),
    }


async def remove_from_team(db: Prisma, therapist_id: str, reason: str = ""):
    t = await db.therapist.find_unique(where={"id": therapist_id})
    if not t:
        return None

    await db.user.update(
        where={"id": t.userId},
        data={"status": "REJECTED"},
    )
    await reverse_referral_for_referee(db, t.userId, "Referred therapist removed")
    await db.therapist.update(
        where={"id": therapist_id},
        data={"statusOverride": "Removed", "applicationStatus": "REJECTED"},
    )

    return {
        "success": True,
        "message": f"Therapist removed from team. Reason: {reason}" if reason else "Therapist removed from team",
        "therapistId": therapist_id,
    }


async def delete_admin_performance(db: Prisma, therapist_id: str):
    t = await db.therapist.find_unique(where={"id": therapist_id})
    if not t:
        return False

    await prepare_therapist_deletion(db, therapist_id)
    await db.therapist.delete(where={"id": therapist_id})
    await db.user.delete(where={"id": t.userId})
    return True


async def create_therapist_by_admin(db: Prisma, data: dict):
    from app.services.auth import hash_password

    password = hash_password(data["password"])

    user = await db.user.create(
        data={
            "name": data["name"],
            "email": data["email"],
            "password": password,
            "role": "THERAPIST",
            "city": data["city"],
            **phone_columns(data.get("phone"), allow_clear=True),
            "specialty": data["specialty"],
            "status": "APPROVED",
            "referralCode": generate_referral_code(),
        }
    )

    therapist = await db.therapist.create(
        data={
            "userId": user.id,
            "name": data["name"],
            "specialty": data["specialty"],
            "city": data["city"],
            "gender": data["gender"],
            "price": data["price"],
            "experience": data["experience"],
            "bio": data.get("bio", ""),
        }
    )

    doc_types = []
    if data.get("citizenshipNumber"):
        doc_types.append(("Government ID", data["citizenshipNumber"]))
    if data.get("panNumber"):
        doc_types.append(("PAN Card", data["panNumber"]))
    if data.get("medicalLicenseUrl"):
        doc_types.append(("Practice license", data["medicalLicenseUrl"]))
    if data.get("certificateUrl"):
        doc_types.append(("Certification", data["certificateUrl"]))

    for doc_type, doc_value in doc_types:
        await db.verification.create(
            data={
                "therapistId": therapist.id,
                "documentType": doc_type,
                "status": "Pending review",
                "reportedBy": "Admin",
                "phone": user.phone,
            }
        )

    return {
        "id": therapist.id,
        "userId": user.id,
        "name": therapist.name,
        "email": user.email,
        "phone": user.phone,
        "city": therapist.city,
        "specialty": therapist.specialty,
        "gender": therapist.gender,
        "price": therapist.price,
        "experience": therapist.experience,
        "bio": therapist.bio,
        "createdAt": therapist.createdAt.isoformat() if therapist.createdAt else "",
        "updatedAt": therapist.updatedAt.isoformat() if therapist.updatedAt else "",
    }
