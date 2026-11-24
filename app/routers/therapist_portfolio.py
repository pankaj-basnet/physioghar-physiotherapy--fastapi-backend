"""The therapist's bio and portfolio routes (SCRUM-150).

A therapist edits their own certifications, work photos and documents here;
admins review certifications and remove work photos. The text fields of the bio
(headline, about, specialties, languages) go through ``PUT /therapists/me/profile``.

These routes use the lenient auth dependency, like the profile and document
routes they sit beside: a therapist who is not approved yet fills in their
portfolio while they wait.
"""

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from prisma import Prisma
from prisma.enums import Role

from app import get_admin_user, get_current_user_lenient, get_db
from app.models.portfolio import (
    AdminPortfolioResponse,
    CertificationResponse,
    CertificationVerdict,
    DocumentUploadResponse,
    PortfolioOptions,
    WorkPhotoResponse,
)
from app.routers.uploads import THERAPISTS_ROOT
from app.services import portfolio
from app.services import portfolio_rules as rules
from app.services.activity_log import log_admin_activity

router = APIRouter(prefix="/therapists", tags=["Therapist portfolio"])
admin_router = APIRouter(prefix="/admin", tags=["Therapist portfolio"])


async def _own_therapist(db: Prisma, user):
    if user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    therapist = await db.therapist.find_unique(where={"userId": user.id})
    if therapist is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return therapist


async def _read(file: UploadFile) -> tuple[str, bytes]:
    """The file's name and bytes; one byte past the limit is read so that an
    oversized upload is noticed without holding all of it."""
    return file.filename or "file", await file.read(rules.FILE_MAX_BYTES + 1)


@router.get("/me/portfolio/options", response_model=PortfolioOptions)
async def portfolio_options(
    current_user=Depends(get_current_user_lenient),
):
    """The specialties, languages and document slots to offer, with the limits."""
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    return portfolio.options()


@router.post(
    "/me/documents/{slot}",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_document(
    slot: str,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Upload or replace one of the portfolio documents. It waits for review; a
    verified file of the slot stays valid meanwhile."""
    therapist = await _own_therapist(db, current_user)
    if slot not in rules.DOCUMENT_SLOTS:
        raise rules.fail(404, "UNKNOWN_SLOT", "Unknown document.")
    name, content = await _read(file)
    row = await portfolio.replace_document(
        db,
        therapist,
        THERAPISTS_ROOT,
        slot,
        filename=name,
        content=content,
        phone=current_user.phone,
    )
    return {
        "document": portfolio.document_payload(row),
        "reviewEtaHours": rules.DOCUMENT_REVIEW_HOURS,
    }


@router.post(
    "/me/certifications",
    response_model=CertificationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_certification(
    title: str = Form(""),
    issuer: str = Form(""),
    year: str | None = Form(None),
    showOnPublicProfile: bool = Form(True),
    file: UploadFile | None = File(None),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    therapist = await _own_therapist(db, current_user)
    fields = portfolio.checked_certification_fields(
        {"title": title, "issuer": issuer, "year": year, "showOnPublicProfile": showOnPublicProfile}
    )
    upload = await _read(file) if file is not None else None
    row = await portfolio.create_certification(db, therapist, THERAPISTS_ROOT, fields, upload)
    return portfolio.certification_payload(row)


@router.put("/me/certifications/{certification_id}", response_model=CertificationResponse)
async def update_certification(
    certification_id: str,
    title: str | None = Form(None),
    issuer: str | None = Form(None),
    year: str | None = Form(None),
    showOnPublicProfile: bool | None = Form(None),
    clearYear: bool = Form(False),
    file: UploadFile | None = File(None),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Change what is sent; what is not sent stays. ``clearYear=true`` removes
    the year (an empty form field reads as "not sent")."""
    therapist = await _own_therapist(db, current_user)
    cert = await portfolio.find_own_certification(db, therapist.id, certification_id)
    sent = {
        "title": title,
        "issuer": issuer,
        "year": "" if clearYear else year,
        "showOnPublicProfile": showOnPublicProfile,
    }
    fields = portfolio.checked_certification_fields(
        {key: value for key, value in sent.items() if value is not None}
    )
    upload = await _read(file) if file is not None else None
    row = await portfolio.update_certification(db, therapist, THERAPISTS_ROOT, cert, fields, upload)
    return portfolio.certification_payload(row)


@router.delete("/me/certifications/{certification_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_certification(
    certification_id: str,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    therapist = await _own_therapist(db, current_user)
    cert = await portfolio.find_own_certification(db, therapist.id, certification_id)
    await portfolio.delete_certification(db, therapist, THERAPISTS_ROOT, cert)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/me/work-photos",
    response_model=WorkPhotoResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_work_photo(
    file: UploadFile = File(...),
    consent: bool = Form(False),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Add a photo of the therapist's setup or work (up to 6). It is live at
    once. ``consent`` confirms no patient is shown without their consent; it is
    needed with the first photo and remembered."""
    therapist = await _own_therapist(db, current_user)
    name, content = await _read(file)
    row = await portfolio.add_work_photo(
        db, therapist, THERAPISTS_ROOT, filename=name, content=content, consent=consent
    )
    return portfolio.work_photo_payload(row)


@router.delete("/me/work-photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_work_photo(
    photo_id: str,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    therapist = await _own_therapist(db, current_user)
    await portfolio.remove_work_photo(db, therapist.id, THERAPISTS_ROOT, photo_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Admin ──────────────────────────────────────────────────────────────────


async def _therapist_or_404(db: Prisma, therapist_id: str):
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    if therapist is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return therapist


@admin_router.get("/therapists/{therapist_id}/portfolio", response_model=AdminPortfolioResponse)
async def admin_portfolio(
    therapist_id: str,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    therapist = await _therapist_or_404(db, therapist_id)
    return {
        "certifications": [
            portfolio.certification_payload(c)
            for c in await portfolio.certifications_of(db, therapist.id)
        ],
        "workPhotos": [
            portfolio.work_photo_payload(w) for w in await portfolio.work_photos_of(db, therapist.id)
        ],
    }


@admin_router.put(
    "/therapists/{therapist_id}/certifications/{certification_id}",
    response_model=CertificationResponse,
)
async def admin_certification_verdict(
    therapist_id: str,
    certification_id: str,
    data: CertificationVerdict,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    if data.status not in portfolio.CERTIFICATION_VERDICTS:
        raise rules.fail(422, "STATUS", "Status must be Verified, Rejected or Pending review.", "status")
    therapist = await _therapist_or_404(db, therapist_id)
    row = await portfolio.set_certification_status(
        db, therapist.id, certification_id, data.status, data.note
    )
    await log_admin_activity(
        db, admin.id, "CERTIFICATION_VERDICT", "TherapistCertification", row.id,
        {"status": data.status, "note": data.note},
    )
    return portfolio.certification_payload(row)


@admin_router.delete(
    "/therapists/{therapist_id}/work-photos/{photo_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def admin_remove_work_photo(
    therapist_id: str,
    photo_id: str,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    therapist = await _therapist_or_404(db, therapist_id)
    await portfolio.remove_work_photo(db, therapist.id, THERAPISTS_ROOT, photo_id)
    await log_admin_activity(
        db, admin.id, "REMOVE_WORK_PHOTO", "TherapistWorkPhoto", photo_id,
        {"therapistId": therapist.id},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
