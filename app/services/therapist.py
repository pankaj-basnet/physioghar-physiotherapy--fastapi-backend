from datetime import datetime, timedelta

from prisma import Prisma

from app.clock import is_no_response, nepal_now

from app.media import first_photo_url, thumb_url
from app.services import portfolio, portfolio_rules
from app.services.payout_retention import prepare_therapist_deletion
from app.services.photo_policy import patient_photo_links, profile_photos
from app.services.phone import set_user_phone
from app.services.review import get_review_page, review_item
from app.services.review_rules import display_name
from app.services.session_completion import completion_fields
from app.services.referrals import ensure_referral_code, referral_link
from app.services.therapist_service_area import moves_base_point


async def get_therapists(
    db: Prisma,
    skip: int = 0,
    limit: int = 100,
    search: str | None = None,
    city: str | None = None,
    specialty: str | None = None,
    gender: str | None = None,
    clinic_id: str | None = None,
    include_unapproved: bool = False,
):
    where = {}
    if not include_unapproved:
        # Public listings only surface verified therapists — exclude
        # under-review (PENDING) and suspended/rejected accounts.
        where["user"] = {"status": "APPROVED"}

    if clinic_id:
        where["clinicId"] = clinic_id


    if search:
        where["OR"] = [
            {"name": {"contains": search, "mode": "insensitive"}},
            {"specialty": {"contains": search, "mode": "insensitive"}},
            {"city": {"contains": search, "mode": "insensitive"}},
            {"gender": {"contains": search, "mode": "insensitive"}},
        ]
    if city:
        where["city"] = city
    if specialty:
        where["specialty"] = specialty
    if gender:
        where["gender"] = gender

    therapists = await db.therapist.find_many(
        where=where,
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
        # An INFO_ONLY therapist is rendered from their workplace, so the
        # clinic comes back with the listing rather than in a second call.
        include={"clinic": True},
    )
    total = await db.therapist.count(where=where)
    return therapists, total


async def get_therapist(db: Prisma, therapist_id: str):
    return await db.therapist.find_unique(
        where={"id": therapist_id}, include={"clinic": True}
    )


async def get_therapist_by_user(db: Prisma, user_id: str):
    return await db.therapist.find_unique(where={"userId": user_id})


async def create_therapist(db: Prisma, user_id: str, data: dict):
    return await db.therapist.create(data={"userId": user_id, **data})


async def update_therapist(db: Prisma, therapist_id: str, data: dict):
    return await db.therapist.update(where={"id": therapist_id}, data=data)


async def get_therapist_profile(db: Prisma, user_id: str):
    user = await db.user.find_unique(where={"id": user_id})
    if not user:
        return None
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if not therapist:
        return None

    verifications = await db.verification.find_many(
        where={"therapistId": therapist.id},
        order={"createdAt": "desc"},
    )
    documents = [portfolio.document_payload(v) for v in portfolio.current_documents(verifications)]

    return {
        "id": therapist.id,
        "userId": user.id,
        "name": therapist.name or user.name,
        "email": user.email,
        "phone": user.phone or "",
        "city": therapist.city or "",
        "specialty": therapist.specialty or "General",
        "gender": therapist.gender or "Male",
        "dob": user.dob.date().isoformat() if getattr(user, "dob", None) else None,
        "licenseNumber": therapist.licenseNumber or "",
        "price": therapist.price or 0.0,
        "experience": therapist.experience or 0,
        "bio": therapist.bio or "",
        "mediaUrls": therapist.mediaUrls,
        "photo": first_photo_url(therapist.mediaUrls),
        "photoThumb": thumb_url(first_photo_url(therapist.mediaUrls)),
        "documents": documents,
        "listingType": therapist.listingType or "BOOKABLE",
        "latitude": therapist.latitude,
        "longitude": therapist.longitude,
        "serviceRadiusKm": therapist.serviceRadiusKm,
        "baseLocationLabel": getattr(therapist, "baseLocationLabel", None),
        **await portfolio.profile_extras(db, therapist, verifications),
    }


async def update_therapist_profile(db: Prisma, user_id: str, data: dict):
    user_fields = {}
    therapist_fields = {}

    user_field_keys = {"name", "city", "specialty"}
    therapist_field_keys = {
        "name", "city", "specialty", "gender", "price", "experience", "bio",
        "mediaUrls", "licenseNumber", "headline", "specialties", "languages",
        # Own coverage. listingType and clinicId are deliberately absent --
        # a therapist must not be able to opt themselves out of bookings.
        "latitude", "longitude", "serviceRadiusKm",
    }

    existing = await db.therapist.find_unique(where={"userId": user_id})
    data = portfolio_rules.apply_profile_content_rules(data, existing)

    phone = data.get("phone")
    for key, value in data.items():
        if key in user_field_keys and value is not None:
            user_fields[key] = value
        if key in therapist_field_keys and value is not None:
            therapist_fields[key] = value
    if data.get("headline") == "":
        therapist_fields["headline"] = None
    if data.get("dob"):
        # Validated as YYYY-MM-DD by the request model; kept on the user row.
        user_fields["dob"] = datetime.fromisoformat(data["dob"])

    if user_fields:
        await db.user.update(where={"id": user_id}, data=user_fields)
    if phone is not None:
        await set_user_phone(db, user_id, phone, allow_clear=True)

    if existing:
        if moves_base_point(existing, therapist_fields):
            therapist_fields["baseLocationLabel"] = None
        if therapist_fields:
            await db.therapist.update(where={"userId": user_id}, data=therapist_fields)
        new_name = therapist_fields.get("name")
        if new_name and new_name != existing.name:
            await _tell_admin_of_name_change(db, user_id, existing, new_name)
    else:
        user = await db.user.find_unique(where={"id": user_id})
        create_data = {
            "userId": user_id,
            "name": therapist_fields.get("name") or (user.name if user else "Therapist"),
            "specialty": therapist_fields.get("specialty") or (user.specialty if user and user.specialty else "General"),
            "city": therapist_fields.get("city") or (user.city if user and user.city else "Kathmandu"),
            "gender": therapist_fields.get("gender") or "Male",
            "price": therapist_fields.get("price") or 1000.0,
            "experience": therapist_fields.get("experience") or 1,
            "bio": therapist_fields.get("bio") or "",
        }
        await db.therapist.create(data=create_data)

    return await get_therapist_profile(db, user_id)


async def _tell_admin_of_name_change(db: Prisma, user_id: str, therapist, new_name: str) -> None:
    """The licence and ID carry a legal name: once verified, a rename is flagged."""
    user = await db.user.find_unique(where={"id": user_id})
    if user is not None and user.status == "APPROVED":
        await portfolio.notify_admin_of_name_change(db, therapist, therapist.name, new_name)


async def delete_therapist(db: Prisma, therapist_id: str):
    await prepare_therapist_deletion(db, therapist_id)
    await db.therapist.delete(where={"id": therapist_id})


async def get_therapist_dashboard(db: Prisma, user_id: str):
    user = await db.user.find_unique(where={"id": user_id})
    if not user:
        return None

    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if not therapist:
        return None

    # Nepal's today, not the container's (UTC): from 00:00 to 05:45 NPT the
    # schedule showed yesterday.
    now = nepal_now()
    week_start = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    sessions_this_week = await db.session.count(
        where={"therapistId": therapist.id, "date": {"gte": week_start}}
    )

    all_sessions = await db.session.find_many(
        where={"therapistId": therapist.id},
    )
    total_patients = len({s.patientId for s in all_sessions})

    completed_this_month = await db.session.find_many(
        where={
            "therapistId": therapist.id,
            "date": {"gte": month_start},
            "status": "COMPLETED",
        },
    )
    earnings = sum(s.fee for s in completed_this_month)

    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today + timedelta(days=1)

    today_sessions_raw = await db.session.find_many(
        where={
            "therapistId": therapist.id,
            "date": {"gte": today, "lt": today_end},
            "status": {"in": ["SCHEDULED", "IN_PROGRESS"]},
        },
        include={"patient": True},
        order={"time": "asc"},
    )

    today_photos = await profile_photos(db, [s.patientId for s in today_sessions_raw])
    today_payment_map: dict = {}
    today_ids = [s.id for s in today_sessions_raw]
    if today_ids:
        today_payments = await db.payment.find_many(
            where={"sessionId": {"in": today_ids}},
        )
        for p in today_payments:
            current = today_payment_map.get(p.sessionId)
            if current is None or str(getattr(p, "status", "") or "") == "COMPLETED":
                today_payment_map[p.sessionId] = p
    today_sessions = []
    for s in today_sessions_raw:
        photo, photo_thumb = patient_photo_links(today_photos.get(s.patientId), s.status)
        payment = today_payment_map.get(s.id)
        today_sessions.append(
            {
                "id": s.id,
                "time": s.time,
                "patient": s.patient.name if s.patient else "Unknown",
                "patientId": s.patientId,
                "address": s.address or "",
                # Only scheduled and in-progress sessions reach this list, so
                # the point needs no booking check here.
                "latitude": getattr(s, "latitude", None),
                "longitude": getattr(s, "longitude", None),
                "landmark": getattr(s, "landmark", None),
                "outsideServiceArea": bool(getattr(s, "outsideServiceArea", False)),
                "noResponse": is_no_response(s),
                **completion_fields(s),
                "type": s.type,
                # Display label; the raw code below drives the timer UI.
                "status": (
                    "In progress"
                    if str(getattr(s.status, "value", s.status) or "") == "IN_PROGRESS"
                    else "Confirmed"
                ),
                "statusCode": str(getattr(s.status, "value", s.status) or ""),
                "startedAt": getattr(s, "startedAt", None),
                "endedAt": getattr(s, "endedAt", None),
                "durationMinutes": getattr(s, "durationMinutes", None),
                "plannedMinutes": getattr(s, "plannedMinutes", None),
                "fee": s.fee,
                "paymentMethod": getattr(payment, "method", "") or "" if payment else "",
                "paymentStatus": getattr(payment, "status", "") or "" if payment else "",
                "patientPhoto": photo,
                "patientPhotoThumb": photo_thumb,
            }
        )

    recent_reports_raw = await db.report.find_many(
        where={"therapistId": therapist.id},
        include={"patient": True},
        order={"createdAt": "desc"},
        take=5,
    )
    recent_reports = [
        {
            "id": r.id,
            "patient": r.patient.name if r.patient else "Unknown",
            "kind": _detect_report_kind(r),
            "title": r.title or "",
            "content": r.content or "",
            "files": [u.strip() for u in r.fileUrl.split(",") if u.strip()] if r.fileUrl else [],
            "date": r.createdAt.strftime("%-d %b") if r.createdAt else "",
        }
        for r in recent_reports_raw
    ]

    recent_reviews_raw = await db.review.find_many(
        where={"therapistId": therapist.id},
        include={"patient": True, "session": True},
        order={"createdAt": "desc"},
        take=5,
    )
    review_photos = await profile_photos(db, [rv.patientId for rv in recent_reviews_raw])
    recent_ratings = []
    for rv in recent_reviews_raw:
        # Only on the therapist's own screen, and only when the review sits on a
        # real booking with them. A public reviews list, if one is ever added,
        # must not carry this.
        photo, photo_thumb = patient_photo_links(
            review_photos.get(rv.patientId),
            getattr(getattr(rv, "session", None), "status", None),
        )
        recent_ratings.append(
            {
                "id": rv.id,
                "name": rv.patient.name if rv.patient else "Unknown",
                "stars": rv.rating,
                "text": rv.comment or "",
                "photo": photo,
                "photoThumb": photo_thumb,
            }
        )

    code = await ensure_referral_code(db, user)
    link = referral_link(code)

    return {
        "name": user.name or "Therapist",
        "sessionsThisWeek": sessions_this_week,
        "totalPatients": total_patients,
        "earningsThisMonth": earnings,
        "averageRating": therapist.rating or 0.0,
        "todaySessions": today_sessions,
        "recentUploads": recent_reports,
        "publicProfile": {
            "name": therapist.name or user.name or "Therapist",
            "specialty": therapist.specialty or "General",
            "experience": therapist.experience or 0,
            "rating": therapist.rating or 0.0,
            "totalReviews": therapist.reviews or 0,
        },
        "recentRatings": recent_ratings,
        "referralCode": code,
        "referralLink": link,
    }


async def get_therapist_reviews(
    db: Prisma,
    user_id: str,
    *,
    sort: str = "newest",
    limit: int = 20,
    cursor: str | None = None,
    skip: int = 0,
):
    """The reviews left for this therapist: the ratings page and the legacy list.

    ``None`` when the user has no therapist profile. `reviews`, `total` and
    `averageRating` keep the shape released apps read; they come from the same
    page as `items`, so there is one query for both. `ValueError` for a bad
    cursor.
    """
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if not therapist:
        return None

    summary, rows, next_cursor = await get_review_page(
        db,
        therapist.id,
        sort=sort,
        limit=limit,
        cursor=cursor,
        skip=skip,
        include={"patient": True, "session": True},
    )
    photos = await profile_photos(db, [rv.patientId for rv in rows if rv.showName])

    legacy = []
    for rv in rows:
        # A reviewer who chose to stay anonymous is anonymous to the therapist
        # too; for the rest the same rule as everywhere else decides whether
        # the photo goes with the name.
        photo, photo_thumb = patient_photo_links(
            photos.get(rv.patientId) if rv.showName else None,
            getattr(getattr(rv, "session", None), "status", None),
        )
        legacy.append(
            {
                "id": rv.id,
                "name": display_name(rv.patient.name if rv.patient else None, rv.showName),
                "stars": rv.rating,
                "text": rv.comment or "",
                "createdAt": rv.createdAt,
                "photo": photo,
                "photoThumb": photo_thumb,
            }
        )
    return {
        "summary": summary,
        "items": [review_item(rv) for rv in rows],
        "nextCursor": next_cursor,
        "reviews": legacy,
        "total": summary["count"],
        "averageRating": therapist.rating or 0.0,
    }


def _detect_report_kind(report) -> str:
    if not report.fileUrl:
        return "note"
    ext = report.fileUrl.rsplit(".", 1)[-1].lower() if "." in report.fileUrl else ""
    if ext in ("jpg", "jpeg", "png", "gif", "webp"):
        return "x-ray"
    if ext in ("mp4", "mov", "avi", "webm"):
        return "video"
    return "note"
