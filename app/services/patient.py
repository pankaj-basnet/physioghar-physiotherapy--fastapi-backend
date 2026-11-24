import re
import secrets
import string
from datetime import datetime, timezone

from prisma import Prisma

from app.config import settings

from app.clock import nepal_now
from app.media import first_photo_url, thumb_url
from app.services.photo_policy import is_real_booking, patient_photo_links
from app.services.referrals import ensure_referral_code, referral_link

#: A booking that is still on: confirmed, under way, or with a change pending.
ACTIVE_STATUSES = ["SCHEDULED", "IN_PROGRESS", "RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"]


def generate_referral_code() -> str:
    chars = string.ascii_uppercase + string.digits
    suffix = "".join(secrets.choice(chars) for _ in range(8))
    return f"SAHA-{suffix}"


async def get_patient_profile(db: Prisma, user_id: str):
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    return profile


PROFILE_INCOMPLETE_CODE = "PROFILE_INCOMPLETE"
PROFILE_INCOMPLETE_MESSAGE = "Please complete your profile before booking a session."


def _filled(value) -> bool:
    return bool(value.strip()) if isinstance(value, str) else value is not None


async def missing_booking_fields(db: Prisma, user) -> list[str]:
    """Profile fields a patient must fill in before they can book, in the
    order the app shows them. Empty list when the profile is complete.

    The patient profile is read first and the `User` row is the fallback,
    matching how the profile is created (`upsert_patient_profile`). The phone
    is always `User.phone`: the profile only mirrors it.
    """
    profile = await db.patientprofile.find_unique(where={"userId": user.id})

    def pick(field: str):
        value = getattr(profile, field, None) if profile else None
        return value if _filled(value) else getattr(user, field, None)

    gender = pick("gender")
    missing = []
    if not _filled(pick("name")):
        missing.append("name")
    if not _filled(getattr(user, "phone", None)):
        missing.append("phone")
    elif settings.booking_requires_verified_phone and not getattr(user, "phoneVerifiedAt", None):
        missing.append("phoneVerified")
    if not _filled(pick("city")):
        missing.append("city")
    if not _filled(pick("dob")):
        missing.append("dob")
    # "Any" is the default a profile is created with, not a real answer.
    if not _filled(gender) or str(gender).strip().casefold() == "any":
        missing.append("gender")
    return missing


def profile_incomplete_detail(missing: list[str]) -> dict:
    """HTTPException detail for a refused booking (same shape as
    `outside_area_detail`: clients match `detail.code`)."""
    return {
        "code": PROFILE_INCOMPLETE_CODE,
        "message": PROFILE_INCOMPLETE_MESSAGE,
        "missingFields": missing,
    }


async def upsert_patient_profile(db: Prisma, user_id: str, data: dict):
    # The profile phone is not written from here: `User.phone` is the source and
    # `set_user_phone` mirrors it, so a profile is created from the user's number.
    data = {k: v for k, v in data.items() if k != "phone"}
    existing = await db.patientprofile.find_unique(where={"userId": user_id})
    
    if existing:
        update_data = {k: v for k, v in data.items() if v is not None}
        if not update_data:
            return existing
        profile = await db.patientprofile.update(
            where={"userId": user_id},
            data=update_data,
        )
    else:
        user = await db.user.find_unique(where={"id": user_id})
        filtered = {k: v for k, v in data.items() if v is not None}
        create_data = {
            "userId": user_id,
            "name": filtered.get("name") or (user.name if user else "Patient"),
            "phone": user.phone if user and user.phone else "",
            "city": filtered.get("city") or (user.city if user and user.city else "Kathmandu"),
            "gender": filtered.get("gender") or "Any",
            "address": filtered.get("address")
        }
        if "address" in filtered:
            create_data["address"] = filtered["address"]
        if "history" in filtered:
            create_data["history"] = filtered["history"]
        if "dob" in filtered:
            create_data["dob"] = filtered["dob"]
        if "emergencyName" in filtered:
            create_data["emergencyName"] = filtered["emergencyName"]
        if "emergencyRelation" in filtered:
            create_data["emergencyRelation"] = filtered["emergencyRelation"]
        if "emergencyPhone" in filtered:
            create_data["emergencyPhone"] = filtered["emergencyPhone"]
        if "notifEmail" in filtered:
            create_data["notifEmail"] = filtered["notifEmail"]
        if "notifSms" in filtered:
            create_data["notifSms"] = filtered["notifSms"]
        profile = await db.patientprofile.create(data=create_data)
    
    return profile


async def get_patient_dashboard(db: Prisma, user_id: str):
    user = await db.user.find_unique(where={"id": user_id})
    if not user:
        return None

    # One definition of each count, shared by the app's Account and Recovery
    # screens and the web overview (QA DATA-01 found 20 vs 10 completed and
    # 0 vs 9 upcoming between them):
    #   total     -- real bookings: not cancelled, not an unpaid hold;
    #   completed -- marked complete;
    #   upcoming  -- still on, and dated today or later in Nepal. A visit from
    #                July still marked SCHEDULED is overdue, not upcoming.
    now = nepal_now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total_sessions = await db.session.count(
        where={"patientId": user_id, "status": {"notIn": ["CANCELLED", "PENDING_HOLD"]}}
    )
    completed_sessions = await db.session.count(
        where={"patientId": user_id, "status": "COMPLETED"}
    )
    upcoming_sessions = await db.session.count(
        where={
            "patientId": user_id,
            "status": {"in": ACTIVE_STATUSES},
            "date": {"gte": today},
        }
    )

    sessions = await db.session.find_many(
        where={"patientId": user_id, "status": "SCHEDULED", "date": {"gte": today}},
        # Same-day visits: the earlier one is the "next" one.
        order=[{"date": "asc"}, {"time": "asc"}],
    )

    next_session = None
    for session in sessions:
        try:
            hours, minutes = (int(part) for part in session.time.split(":")[:2])
        except (ValueError, AttributeError):
            continue
        # Slot times are Nepal wall-clock; compare them with Nepal's now, not
        # UTC's, or the "next" visit is off by 5h45m.
        d = session.date
        session_dt = datetime(d.year, d.month, d.day, hours, minutes)
        if session_dt <= now:
            continue
        therapist = await db.therapist.find_unique(
            where={"id": session.therapistId}
        )
        media = getattr(therapist, "mediaUrls", None) if therapist else None
        photo = first_photo_url(media) if isinstance(media, str) else None
        next_session = {
            "id": session.id,
            "therapistName": therapist.name if therapist else "Unknown",
            "therapistId": session.therapistId,
            "date": session.date.isoformat(),
            "time": session.time,
            "type": session.type,
            "status": session.status,
            "therapistPhoto": photo,
            "therapistPhotoThumb": thumb_url(photo),
        }
        break

    code = await ensure_referral_code(db, user)
    link = referral_link(code)

    return {
        "name": user.name,
        "totalSessions": total_sessions,
        "completedSessions": completed_sessions,
        "upcomingSessions": upcoming_sessions,
        "nextSession": next_session,
        "referralCode": code,
        "referralLink": link,
    }


async def get_patient_referral(db: Prisma, user_id: str):
    user = await db.user.find_unique(where={"id": user_id})
    if not user:
        return None

    code = await ensure_referral_code(db, user)
    return {"code": code, "link": referral_link(code)}


def _photo_of(user) -> str | None:
    profile = getattr(user, "patientProfile", None)
    photo = getattr(profile, "photo", None) if profile else None
    return photo if isinstance(photo, str) and photo else None


# What a phone search may be made of: digits and the punctuation people type
# or paste a number with. Anything else is a name or an id, not a number.
_PHONE_QUERY = re.compile(r"^[\d\s\-+().]+$")


def patient_search_clauses(search: str) -> list[dict]:
    """The OR clauses for one "My Patients" search box.

    Matches the name, the id (substring of the raw text), and -- when the text
    looks like a phone number -- both stored forms: ``User.phone`` (national
    10 digits) and ``User.phoneE164`` (``+977...``). Email is deliberately not
    searched.
    """
    text = search.strip()
    clauses: list[dict] = [
        {"name": {"contains": text, "mode": "insensitive"}},
        {"id": {"contains": text, "mode": "insensitive"}},
    ]
    digits = re.sub(r"\D", "", text)
    if digits and _PHONE_QUERY.match(text):
        national = {digits}
        if digits.startswith("977") and len(digits) > 10:
            national.add(digits[-10:])
        clauses.extend({"phone": {"contains": d}} for d in sorted(national, key=len, reverse=True))
        clauses.append({"phoneE164": {"contains": digits}})
    return clauses


async def get_my_patients(
    db: Prisma,
    therapist_user_id: str,
    *,
    search: str | None = None,
    condition: str | None = None,
    skip: int = 0,
    limit: int = 10,
):
    from datetime import timezone

    therapist = await db.therapist.find_unique(where={"userId": therapist_user_id})
    if not therapist:
        return {"patients": [], "total": 0}

    sessions = await db.session.find_many(
        where={"therapistId": therapist.id},
        order={"date": "desc"},
    )

    patient_map: dict[str, dict] = {}
    for s in sessions:
        pid = s.patientId
        if pid not in patient_map:
            patient_map[pid] = {
                "id": pid,
                "sessions": 0,
                "last": s.date.isoformat(),
                "notes": s.notes or "",
                "booked": False,
            }
        patient_map[pid]["sessions"] += 1
        # One row per patient, so the photo shows if any of their sessions with
        # this therapist is a real booking.
        if is_real_booking(getattr(s, "status", None)):
            patient_map[pid]["booked"] = True
        if not patient_map[pid]["notes"] and s.notes:
            patient_map[pid]["notes"] = s.notes

    patient_ids = list(patient_map.keys())
    if not patient_ids:
        return {"patients": [], "total": 0}

    where: dict = {"id": {"in": patient_ids}}
    filters: list[dict] = []
    if search and search.strip():
        filters.append({"OR": patient_search_clauses(search)})
    if condition:
        filters.append({"condition": {"equals": condition, "mode": "insensitive"}})
    if len(filters) == 1:
        where.update(filters[0])
    elif filters:
        where["AND"] = filters

    total = await db.user.count(where=where)
    users = await db.user.find_many(
        where=where,
        order={"name": "asc"},
        skip=skip,
        take=limit,
        include={"patientProfile": True},
    )

    # How many reports this therapist filed for each patient on the page.
    filed = await db.report.find_many(
        where={
            "therapistId": therapist.id,
            "patientId": {"in": [u.id for u in users]},
        }
    )
    report_counts: dict[str, int] = {}
    for r in filed:
        report_counts[r.patientId] = report_counts.get(r.patientId, 0) + 1

    result = []
    for u in users:
        meta = patient_map.get(u.id, {})
        photo, photo_thumb = patient_photo_links(
            _photo_of(u), None if meta.get("booked") else "CANCELLED"
        )
        last_val = meta.get("last", "")
        if hasattr(last_val, "isoformat"):
            if last_val.tzinfo is None:
                last_val = last_val.replace(tzinfo=timezone.utc)
            last_val = last_val.isoformat()
        result.append({
            "id": u.id,
            "name": u.name,
            "phone": u.phone or "",
            "condition": u.condition or "",
            "sessions": meta.get("sessions", 0),
            "last": last_val,
            "notes": meta.get("notes", ""),
            "reportCount": report_counts.get(u.id, 0),
            # These are the therapist's own patients -- the same people whose
            # name and number are in this response -- so their photo is too,
            # once there is a real booking behind it.
            "photo": photo,
            "photoThumb": photo_thumb,
        })

    return {"patients": result, "total": total}


async def get_patient_addresses(db: Prisma, user_id: str):
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    if not profile:
        return None

    return await db.patientaddress.find_many(
        where={"patientId": profile.id},
        order={"isDefault": "desc"},
    )


async def create_patient_address(db: Prisma, user_id: str, data: dict):
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    if not profile:
        return None

    address_data = dict(data)
    requested_default = address_data.pop("isDefault", False)

    async with db.tx() as tx:
        count = await tx.patientaddress.count(
            where={"patientId": profile.id}
        )
        is_default = requested_default or count == 0

        if is_default:
            await tx.patientaddress.update_many(
                where={"patientId": profile.id, "isDefault": True},
                data={"isDefault": False},
            )

        return await tx.patientaddress.create(
            data={
                **address_data,
                "patientId": profile.id,
                "isDefault": is_default,
            }
        )


async def update_patient_address(
    db: Prisma, user_id: str, address_id: str, data: dict
):
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    if not profile:
        return None

    async with db.tx() as tx:
        address = await tx.patientaddress.find_unique(
            where={"id": address_id}
        )
        if not address or address.patientId != profile.id:
            return None

        update_data = dict(data)
        if update_data.get("isDefault") is True:
            await tx.patientaddress.update_many(
                where={"patientId": profile.id, "isDefault": True},
                data={"isDefault": False},
            )

        if not update_data:
            return address

        return await tx.patientaddress.update(
            where={"id": address_id},
            data=update_data,
        )


async def delete_patient_address(
    db: Prisma, user_id: str, address_id: str
):
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    if not profile:
        return None

    async with db.tx() as tx:
        address = await tx.patientaddress.find_unique(
            where={"id": address_id}
        )
        if not address or address.patientId != profile.id:
            return None

        await tx.patientaddress.delete(where={"id": address_id})

        if address.isDefault:
            remaining = await tx.patientaddress.find_many(
                where={"patientId": profile.id},
                take=1,
                order={"createdAt": "asc"},
            )
            if remaining:
                await tx.patientaddress.update(
                    where={"id": remaining[0].id},
                    data={"isDefault": True},
                )
        return True