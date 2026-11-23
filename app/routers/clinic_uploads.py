"""Clinic photo files (SCRUM-149).

Unlike a therapist's files, an approved clinic's photos are public: they appear
on the public clinic pages. A clinic that is waiting for review, paused or
rejected shows its photos only to its owner and to admins.
"""

import shutil
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from prisma import Prisma
from prisma.enums import Role

from app import get_current_user, get_db, get_optional_user
from app.models.work import OwnClinicResponse
from app.routers.uploads import (
    UPLOAD_ROOT,
    _delete_photo_files,
    _ensure_thumb,
    _process_photo,
    _sanitize_id,
    _validate_photo_extension,
    _write_photo,
)
from app.services.clinic_owner import (
    attach_photo,
    check_caption,
    check_photo_room,
    clinic_out,
    detach_photo,
)
from app.upload_utils import serve_upload_response, validate_upload_file

CLINICS_ROOT = UPLOAD_ROOT / "Clinics"

router = APIRouter(prefix="/uploads/clinics", tags=["Uploads"])


def remove_clinic_files(clinic_id: str) -> None:
    shutil.rmtree(CLINICS_ROOT / _sanitize_id(clinic_id), ignore_errors=True)


async def _editable_clinic(db: Prisma, user, clinic_id: str):
    """The clinic a photo change applies to: the therapist's own, or any for an
    admin. Somebody else's is a 404, not a 403, so ids are not probed."""
    clinic_id = _sanitize_id(clinic_id)
    if user.role == Role.ADMIN:
        where = {"id": clinic_id}
    elif user.role == Role.THERAPIST:
        therapist = await db.therapist.find_unique(where={"userId": user.id})
        if therapist is None:
            raise HTTPException(status_code=404, detail="Clinic not found")
        where = {"id": clinic_id, "ownerTherapistId": therapist.id}
    else:
        raise HTTPException(status_code=403, detail="Not authorized")
    clinic = await db.clinic.find_first(
        where=where, include={"photos": {"order_by": {"sortOrder": "asc"}}}
    )
    if clinic is None:
        raise HTTPException(status_code=404, detail="Clinic not found")
    return clinic


@router.post("/{clinic_id}/photos", response_model=OwnClinicResponse)
async def upload_clinic_photo(
    clinic_id: str,
    file: UploadFile = File(...),
    caption: str | None = Form(default=None),
    user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    clinic = await _editable_clinic(db, user, clinic_id)
    check_photo_room(clinic)
    label = check_caption(caption)

    original = file.filename or "photo"
    _validate_photo_extension(original)
    content = await file.read()
    _, content = validate_upload_file(original, content)
    main, thumb = _process_photo(content)

    filename = _write_photo(CLINICS_ROOT / clinic.id, main, thumb)
    url = f"/api/v1/uploads/clinics/{clinic.id}/{filename}?name={quote(original)}&size={len(main)}"
    updated = await attach_photo(
        db, clinic, url, label, resubmit=user.role != Role.ADMIN
    )
    return clinic_out(updated)


@router.delete("/{clinic_id}/photos/{photo_id}", response_model=OwnClinicResponse)
async def delete_clinic_photo(
    clinic_id: str,
    photo_id: str,
    user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    clinic = await _editable_clinic(db, user, clinic_id)
    photo, updated = await detach_photo(db, clinic, photo_id)
    _delete_photo_files(CLINICS_ROOT / clinic.id, CLINICS_ROOT, photo.url)
    return clinic_out(updated)


@router.get("/{clinic_id}/{filename}")
async def serve_clinic_file(
    clinic_id: str,
    filename: str,
    user=Depends(get_optional_user),
    db: Prisma = Depends(get_db),
):
    clinic_id = _sanitize_id(clinic_id)
    clinic = await db.clinic.find_unique(where={"id": clinic_id})
    if clinic is None:
        raise HTTPException(status_code=404, detail="File not found")
    public = clinic.isActive and clinic.reviewStatus == "APPROVED"
    if not public and not await _may_see_hidden(db, user, clinic):
        raise HTTPException(status_code=404, detail="File not found")

    file_path = (CLINICS_ROOT / clinic_id / filename).resolve()
    if not file_path.is_relative_to(CLINICS_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")
    _ensure_thumb(file_path)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return serve_upload_response(file_path, filename)


async def _may_see_hidden(db: Prisma, user, clinic) -> bool:
    if user is None:
        return False
    if user.role == Role.ADMIN:
        return True
    if user.role != Role.THERAPIST or not clinic.ownerTherapistId:
        return False
    therapist = await db.therapist.find_unique(where={"userId": user.id})
    return therapist is not None and therapist.id == clinic.ownerTherapistId
