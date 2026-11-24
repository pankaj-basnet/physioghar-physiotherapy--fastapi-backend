"""Clinics a therapist owns, and the work mode that says whether patients may
come to them (SCRUM-149).

A clinic a therapist creates is theirs alone and stays PENDING, hidden from the
public lists, until an admin approves it. Admin-managed clinics (no owner) are
untouched and stay approved.
"""

from fastapi import HTTPException

from prisma import Prisma

from app.models.work import (
    ClinicPhotoOut,
    ClinicWrite,
    OwnClinicResponse,
    WorkResponse,
)

WORK_MODES = ("HOME_VISIT", "CLINIC", "BOTH")
FACILITY_KEYS = (
    "PARKING",
    "WHEELCHAIR_ACCESS",
    "PRIVATE_ROOM",
    "FEMALE_THERAPIST",
    "TENS_ULTRASOUND",
    "EXERCISE_AREA",
    "WAITING_AREA",
    "WASHROOM",
)
PHOTO_CAPTIONS = ("ENTRANCE", "ROOM", "WAITING_AREA", "OTHER")
MIN_PHOTOS_TO_ACTIVATE = 2
MAX_PHOTOS = 8

SERVICE_AREA_REQUIRED = "SERVICE_AREA_REQUIRED"
CLINIC_REQUIRED = "CLINIC_REQUIRED"
CLINIC_PHOTOS_MIN = "CLINIC_PHOTOS_MIN"
CLINIC_PHOTOS_MAX = "CLINIC_PHOTOS_MAX"
UNKNOWN_FACILITY = "UNKNOWN_FACILITY"
UNKNOWN_CAPTION = "UNKNOWN_PHOTO_CAPTION"
HOME_VISITS_NOT_OFFERED = "HOME_VISITS_NOT_OFFERED"
CLINIC_VISITS_NOT_OFFERED = "CLINIC_VISITS_NOT_OFFERED"

_MESSAGES = {
    SERVICE_AREA_REQUIRED: "Set your service area before offering home visits.",
    CLINIC_REQUIRED: "Add an open clinic before offering clinic visits.",
    CLINIC_PHOTOS_MIN: (
        f"Add at least {MIN_PHOTOS_TO_ACTIVATE} photos to open this clinic for bookings."
    ),
    CLINIC_PHOTOS_MAX: f"A clinic can have at most {MAX_PHOTOS} photos.",
    UNKNOWN_FACILITY: "Unknown facility.",
    UNKNOWN_CAPTION: "Unknown photo label.",
    HOME_VISITS_NOT_OFFERED: "This therapist does not offer home visits.",
    CLINIC_VISITS_NOT_OFFERED: "This therapist does not see patients at a clinic.",
}

# What a change to a clinic's shown content sends back to review.
_REVIEWED_FIELDS = ("name", "address", "phone", "latitude", "longitude")


class WorkError(HTTPException):
    """A refusal with a stable `code` clients match on (`detail.code`) and the
    human `message` the error handler also sends at the top level."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(
            status_code=status_code, detail={"code": code, "message": _MESSAGES[code]}
        )
        self.code = code


def offers_home_visits(work_mode) -> bool:
    return work_mode in ("HOME_VISIT", "BOTH")


def offers_clinic(work_mode) -> bool:
    return work_mode in ("CLINIC", "BOTH")


def check_booking_type(therapist, visit_type: str) -> None:
    """Refuse a booking of a kind the therapist's work mode does not offer.
    Raises a 422 `WorkError`; a therapist with no mode set counts as home visits
    only, which is what every therapist did before the setting existed."""
    mode = getattr(therapist, "workMode", None)
    if mode not in WORK_MODES:
        mode = "HOME_VISIT"
    if visit_type == "HOME_VISIT" and not offers_home_visits(mode):
        raise WorkError(422, HOME_VISITS_NOT_OFFERED)
    if visit_type == "CLINIC" and not offers_clinic(mode):
        raise WorkError(422, CLINIC_VISITS_NOT_OFFERED)


# --- shapes ------------------------------------------------------------------


def clinic_out(clinic) -> OwnClinicResponse:
    photos = [ClinicPhotoOut.model_validate(p) for p in (clinic.photos or [])]
    return OwnClinicResponse(
        id=clinic.id,
        name=clinic.name,
        address=clinic.address,
        area=clinic.area,
        city=clinic.city,
        phone=clinic.phone,
        latitude=clinic.latitude,
        longitude=clinic.longitude,
        facilities=list(clinic.facilities or []),
        isActive=clinic.isActive,
        reviewStatus=clinic.reviewStatus,
        reviewNote=clinic.reviewNote,
        photoCount=len(photos),
        photos=photos,
        createdAt=clinic.createdAt,
    )


_WITH_PHOTOS = {"photos": {"order_by": {"sortOrder": "asc"}}}


# --- reads -------------------------------------------------------------------


async def my_therapist(db: Prisma, user):
    therapist = await db.therapist.find_unique(where={"userId": user.id})
    if therapist is None:
        raise HTTPException(status_code=404, detail="Therapist profile not found")
    return therapist


async def list_owned(db: Prisma, therapist_id: str) -> list:
    return await db.clinic.find_many(
        where={"ownerTherapistId": therapist_id},
        include=_WITH_PHOTOS,
        order={"createdAt": "asc"},
    )


async def get_owned(db: Prisma, therapist_id: str, clinic_id: str):
    """The therapist's own clinic, or 404 (also for somebody else's)."""
    clinic = await db.clinic.find_first(
        where={"id": clinic_id, "ownerTherapistId": therapist_id}, include=_WITH_PHOTOS
    )
    if clinic is None:
        raise HTTPException(status_code=404, detail="Clinic not found")
    return clinic


async def work_overview(db: Prisma, therapist) -> WorkResponse:
    owned = await list_owned(db, therapist.id)
    return WorkResponse(
        workMode=therapist.workMode,
        serviceAreaSet=therapist.latitude is not None and therapist.longitude is not None,
        clinics=[clinic_out(c) for c in owned],
    )


# --- work mode ---------------------------------------------------------------


def _counts_as_open(clinic) -> bool:
    return clinic.isActive and clinic.reviewStatus != "REJECTED"


def _has_clinic(therapist, owned: list, excluding: str | None = None) -> bool:
    """An open clinic to see patients at: one the therapist owns that is on and
    not rejected (waiting for review counts, it is their own setting), or the
    workplace an admin assigned them."""
    if any(c.id != excluding and _counts_as_open(c) for c in owned):
        return True
    owned_ids = {c.id for c in owned}
    return bool(therapist.clinicId) and therapist.clinicId not in owned_ids


async def set_work_mode(db: Prisma, therapist, mode: str) -> WorkResponse:
    if offers_home_visits(mode) and (
        therapist.latitude is None or therapist.longitude is None
    ):
        raise WorkError(422, SERVICE_AREA_REQUIRED)
    if offers_clinic(mode):
        owned = await list_owned(db, therapist.id)
        if not _has_clinic(therapist, owned):
            raise WorkError(422, CLINIC_REQUIRED)
    therapist = await db.therapist.update(
        where={"id": therapist.id}, data={"workMode": mode}
    )
    return await work_overview(db, therapist)


# --- clinics -----------------------------------------------------------------


def _facilities(values: list[str]) -> list[str]:
    unique = list(dict.fromkeys(values))
    if any(v not in FACILITY_KEYS for v in unique):
        raise WorkError(422, UNKNOWN_FACILITY)
    return unique


async def sync_primary_clinic(db: Prisma, therapist_id: str) -> None:
    """Point `Therapist.clinicId` (the workplace patients see) at the oldest
    clinic the therapist owns that is approved and open, or clear it. A
    workplace an admin assigned that the therapist does not own is left alone."""
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    if therapist is None:
        return
    owned = await list_owned(db, therapist_id)
    owned_ids = {c.id for c in owned}
    if therapist.clinicId and therapist.clinicId not in owned_ids:
        return
    target = next(
        (c.id for c in owned if c.isActive and c.reviewStatus == "APPROVED"), None
    )
    if therapist.clinicId != target:
        await db.therapist.update(where={"id": therapist_id}, data={"clinicId": target})


def _require_photos_to_open(photo_count: int) -> None:
    if photo_count < MIN_PHOTOS_TO_ACTIVATE:
        raise WorkError(422, CLINIC_PHOTOS_MIN)


async def create_owned(db: Prisma, therapist, data: ClinicWrite):
    facilities = _facilities(data.facilities or [])
    if data.isActive:
        _require_photos_to_open(0)
    clinic = await db.clinic.create(
        data={
            "ownerTherapistId": therapist.id,
            "name": data.name,
            "address": data.address,
            "area": data.area or "",
            "city": data.city or "",
            "phone": data.phone,
            "hours": "",
            "latitude": data.latitude,
            "longitude": data.longitude,
            "facilities": facilities,
            "isActive": False,
            "reviewStatus": "PENDING",
        },
        include=_WITH_PHOTOS,
    )
    return clinic


async def update_owned(db: Prisma, therapist, clinic, data: ClinicWrite):
    photo_count = len(clinic.photos or [])
    changes: dict = {
        "name": data.name,
        "address": data.address,
        "phone": data.phone,
        "latitude": data.latitude,
        "longitude": data.longitude,
    }
    if data.area is not None:
        changes["area"] = data.area
    if data.city is not None:
        changes["city"] = data.city
    if data.facilities is not None:
        changes["facilities"] = _facilities(data.facilities)
    if data.isActive is not None:
        if data.isActive:
            _require_photos_to_open(photo_count)
        elif clinic.isActive:
            owned = await list_owned(db, therapist.id)
            if offers_clinic(therapist.workMode) and not _has_clinic(
                therapist, owned, excluding=clinic.id
            ):
                raise WorkError(409, CLINIC_REQUIRED)
        changes["isActive"] = data.isActive

    reviewed_change = any(getattr(clinic, f) != changes[f] for f in _REVIEWED_FIELDS)
    if reviewed_change and clinic.reviewStatus != "PENDING":
        changes["reviewStatus"] = "PENDING"
        changes["reviewNote"] = None

    updated = await db.clinic.update(
        where={"id": clinic.id}, data=changes, include=_WITH_PHOTOS
    )
    await sync_primary_clinic(db, therapist.id)
    return updated


async def delete_owned(db: Prisma, therapist, clinic) -> None:
    if clinic.isActive and offers_clinic(therapist.workMode):
        owned = await list_owned(db, therapist.id)
        if not _has_clinic(therapist, owned, excluding=clinic.id):
            raise WorkError(409, CLINIC_REQUIRED)
    await db.clinic.delete(where={"id": clinic.id})
    await sync_primary_clinic(db, therapist.id)


# --- photos ------------------------------------------------------------------


def check_caption(caption: str | None) -> str:
    value = (caption or "OTHER").strip().upper()
    if value not in PHOTO_CAPTIONS:
        raise WorkError(422, UNKNOWN_CAPTION)
    return value


def check_photo_room(clinic) -> None:
    if len(clinic.photos or []) >= MAX_PHOTOS:
        raise WorkError(422, CLINIC_PHOTOS_MAX)


async def attach_photo(db: Prisma, clinic, url: str, caption: str, *, resubmit: bool):
    """Record an uploaded photo. A change by the owner sends an approved or
    rejected clinic back to review, since photos are shown publicly."""
    photos = clinic.photos or []
    await db.clinicphoto.create(
        data={
            "clinicId": clinic.id,
            "url": url,
            "caption": caption,
            "sortOrder": max((p.sortOrder for p in photos), default=-1) + 1,
        }
    )
    if resubmit and clinic.reviewStatus != "PENDING":
        await db.clinic.update(
            where={"id": clinic.id},
            data={"reviewStatus": "PENDING", "reviewNote": None},
        )
        if clinic.ownerTherapistId:
            await sync_primary_clinic(db, clinic.ownerTherapistId)
    return await db.clinic.find_unique(where={"id": clinic.id}, include=_WITH_PHOTOS)


async def detach_photo(db: Prisma, clinic, photo_id: str):
    """Delete a photo row. An open clinic left with too few photos is paused.
    Returns (photo, clinic)."""
    photo = next((p for p in (clinic.photos or []) if p.id == photo_id), None)
    if photo is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    await db.clinicphoto.delete(where={"id": photo_id})
    if clinic.isActive and len(clinic.photos) - 1 < MIN_PHOTOS_TO_ACTIVATE:
        await db.clinic.update(where={"id": clinic.id}, data={"isActive": False})
        if clinic.ownerTherapistId:
            await sync_primary_clinic(db, clinic.ownerTherapistId)
    return photo, await db.clinic.find_unique(where={"id": clinic.id}, include=_WITH_PHOTOS)


# --- admin moderation --------------------------------------------------------


async def review_clinic(db: Prisma, clinic_id: str, status: str, note: str | None = None):
    clinic = await db.clinic.find_unique(where={"id": clinic_id})
    if clinic is None:
        raise HTTPException(status_code=404, detail="Clinic not found")
    updated = await db.clinic.update(
        where={"id": clinic_id},
        data={"reviewStatus": status, "reviewNote": note if status == "REJECTED" else None},
        include=_WITH_PHOTOS,
    )
    if clinic.ownerTherapistId:
        await sync_primary_clinic(db, clinic.ownerTherapistId)
    return updated
