"""Patient consent form: patients read and sign it, admin edits and publishes it."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from prisma import Prisma

from app import get_admin_user, get_current_user, get_db
from app.models.consent import (
    AdminConsentOverviewResponse,
    ConsentAcceptRequest,
    ConsentContent,
    ConsentRecordDetailResponse,
    ConsentRecordListResponse,
    ConsentSubjectStatus,
    ConsentVersionResponse,
    MyConsentStatusResponse,
)
from app.rate_limit.dependencies import get_client_ip
from app.services import consent as service
from app.config import settings
from app.services.activity_log import log_admin_activity

router = APIRouter(tags=["Consent"])

CONSENT_REQUIRED_DETAIL = "Please read and accept the patient consent form before booking."
FAMILY_CONSENT_REQUIRED_DETAIL = (
    "Please accept the patient consent form for this family member before booking."
)


async def require_booking_consent(db: Prisma, user, family_member_id: str | None = None) -> None:
    """Refuse a booking without consent for whoever the visit is for (when enforcement is on)."""
    if not settings.consent_enforce_booking:
        return
    if not await service.has_current_consent(db, user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=CONSENT_REQUIRED_DETAIL)
    if family_member_id and not await service.has_current_consent(db, user.id, family_member_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=FAMILY_CONSENT_REQUIRED_DETAIL
        )


def _require_patient(user) -> None:
    if getattr(user, "role", None) != "PATIENT":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only patients sign the consent form.",
        )


# --- patient -----------------------------------------------------------------


@router.get("/consent/current", response_model=ConsentVersionResponse | None)
async def current_form(db: Prisma = Depends(get_db)):
    """The form patients are asked to sign now (public, so it can be read before signing up)."""
    return await service.get_current(db)


@router.get("/consent/me", response_model=MyConsentStatusResponse)
async def my_consent(current_user=Depends(get_current_user), db: Prisma = Depends(get_db)):
    _require_patient(current_user)
    return await service.my_status(db, current_user)


@router.post("/consent/me", response_model=ConsentSubjectStatus, status_code=201)
async def accept_consent(
    data: ConsentAcceptRequest,
    request: Request,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    _require_patient(current_user)
    try:
        return await service.accept(
            db,
            current_user,
            data,
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except service.ConsentOutdated as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except service.ConsentError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.get("/consent/me/records", response_model=ConsentRecordListResponse)
async def my_records(current_user=Depends(get_current_user), db: Prisma = Depends(get_db)):
    """Everything this patient has signed, newest first."""
    _require_patient(current_user)
    records, total = await service.list_records(db, user_id=current_user.id, limit=100)
    return ConsentRecordListResponse(records=records, total=total)


@router.get("/consent/me/records/{record_id}", response_model=ConsentRecordDetailResponse)
async def my_record(
    record_id: str, current_user=Depends(get_current_user), db: Prisma = Depends(get_db)
):
    _require_patient(current_user)
    record = await service.get_record(db, record_id)
    if not record or record.userId != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Consent record not found")
    return record


# --- admin -------------------------------------------------------------------


@router.get("/admin/consent", response_model=AdminConsentOverviewResponse)
async def admin_overview(_admin=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    return await service.admin_overview(db)


@router.put("/admin/consent/draft", response_model=ConsentContent)
async def admin_save_draft(
    content: ConsentContent, admin=Depends(get_admin_user), db: Prisma = Depends(get_db)
):
    saved = await service.save_draft(db, content)
    await log_admin_activity(db, admin.id, "CONSENT_DRAFT_SAVED", "CONSENT_FORM", "draft")
    return saved


@router.post("/admin/consent/publish", response_model=ConsentVersionResponse, status_code=201)
async def admin_publish(admin=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    try:
        published = await service.publish(db, admin.id)
    except service.ConsentError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    await log_admin_activity(
        db,
        admin.id,
        "CONSENT_PUBLISHED",
        "CONSENT_FORM",
        str(published.version),
        {"version": published.version},
    )
    return published


@router.get("/admin/consent/versions/{version}", response_model=ConsentVersionResponse)
async def admin_version(version: int, _admin=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    found = await service.get_version(db, version)
    if not found:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Version not found")
    return found


@router.get("/admin/consent/records", response_model=ConsentRecordListResponse)
async def admin_records(
    search: str | None = None,
    version: int | None = None,
    patientId: str | None = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    records, total = await service.list_records(
        db, search=search, version=version, user_id=patientId, skip=skip, limit=limit
    )
    return ConsentRecordListResponse(records=records, total=total)


@router.get("/admin/consent/records/{record_id}", response_model=ConsentRecordDetailResponse)
async def admin_record(record_id: str, _admin=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    record = await service.get_record(db, record_id)
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Consent record not found")
    return record
