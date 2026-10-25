import uuid
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from prisma import Prisma
from prisma.enums import Role

from app import (
    PaginationParams,
    ReportResponse,
    ReportUpdate,
    create_report,
    delete_report,
    get_current_user,
    get_db,
    get_or_404,
    get_reports_for_patient,
    get_reports_for_therapist,
    notify_report_uploaded,
    pagination_params,
    settings,
    update_report,
)
from app.upload_utils import validate_upload_file, write_upload_file

router = APIRouter(prefix="/reports", tags=["Reports"])

REPORTS_ROOT = Path(settings.upload_dir).resolve() / "Reports"


def _sanitize_id(value: str) -> str:
    safe = Path(value).name
    if safe != value or ".." in value or "/" in value or "\\" in value:
        raise HTTPException(status_code=400, detail="Invalid ID format")
    return safe


async def _save_files(patient_id: str, files: list[UploadFile]) -> list[str]:
    patient_id = _sanitize_id(patient_id)
    patient_dir = REPORTS_ROOT / patient_id
    patient_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    urls: list[str] = []
    for f in files:
        original = f.filename or "file"
        content = await f.read()
        ext, content = validate_upload_file(original, content)

        filename = f"{uuid.uuid4().hex}{ext}"
        dest = patient_dir / filename

        write_upload_file(dest, content)

        size = len(content)
        urls.append(f"/api/v1/uploads/{patient_id}/{filename}?name={original}&size={size}")

    return urls


# ── create report (JSON or multipart) ──


@router.post(
    "", response_model=ReportResponse, status_code=status.HTTP_201_CREATED
)
async def create_new_report(
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
    # ── form fields (ignored when JSON body is sent) ──
    patientId: str = Form(default=""),
    title: str = Form(default=""),
    content: str = Form(default=""),
    sessionId: str | None = Form(default=None),
    # ── files (optional, only in multipart) ──
    files: list[UploadFile] = File(default=[]),
):
    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    # Determine if this is a multipart upload or a JSON body.
    # FastAPI sets Form(...) defaults to "" when no form data is sent,
    # so if patientId is empty we know the client sent JSON.
    if patientId:
        # ── multipart flow: save files, build fileUrl ──
        urls = await _save_files(patientId, files)
        fileUrl = urls[0] if len(urls) == 1 else ",".join(urls) if urls else None

        # resolve therapistId from the current user
        therapist = await db.therapist.find_unique(where={"userId": current_user.id})

        # A therapist may only file a report for a patient they have actually
        # visited (non-cancelled booking). Admins are exempt.
        if current_user.role == Role.THERAPIST:
            if therapist is None:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
            booked = await db.session.count(
                where={
                    "therapistId": therapist.id,
                    "patientId": patientId,
                    "status": {"notIn": ["CANCELLED", "PENDING_HOLD"]},
                }
            )
            if booked == 0:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No booking with this patient",
                )

        report = await create_report(db, {
            "patientId": patientId,
            **({"therapistId": therapist.id} if therapist else {}),
            "title": title,
            "content": content,
            **({"sessionId": sessionId} if sessionId else {}),
            **({"fileUrl": fileUrl} if fileUrl else {}),
        })

        # The patient has no other signal that a report landed -- nothing is
        # emailed for this, and the reports screen is not a place they check.
        background_tasks.add_task(
            notify_report_uploaded,
            db,
            report.id,
            patient_user_id=patientId,
            title=title,
            therapist_name=getattr(therapist, "name", "") if therapist else "",
        )
    else:
        # ── fallback: should not happen from the new frontend,
        #    but kept for backward compat with raw JSON calls ──
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use multipart/form-data with patientId, title, content, and files",
        )

    return ReportResponse.model_validate(report)


# ── list reports ──


@router.get("", response_model=list[ReportResponse])
async def list_reports(
    patient_id: str | None = None,
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role == Role.PATIENT:
        pid = current_user.id
    else:
        pid = patient_id
        if not pid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="patient_id is required for therapists and admins",
            )
    reports, _ = await get_reports_for_patient(db, pid, **pagination)
    return [ReportResponse.model_validate(r) for r in reports]


# ── list reports for therapist (all their patients) ──


@router.get("/therapist")
async def list_therapist_reports(
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    reports, total = await get_reports_for_therapist(
        db, current_user.id, **pagination
    )

    def _report_to_dict(r):
        return {
            "id": r.id,
            "patientId": r.patientId,
            "sessionId": r.sessionId,
            "title": r.title,
            "content": r.content or "",
            "fileUrl": r.fileUrl,
            "patient": r.patient.name if r.patient else "Unknown",
            "files": [u.strip() for u in r.fileUrl.split(",") if u.strip()] if r.fileUrl else [],
            "date": r.createdAt.strftime("%-d %b"),
            "createdAt": r.createdAt.isoformat(),
            "updatedAt": r.updatedAt.isoformat(),
        }

    return {
        "reports": [_report_to_dict(r) for r in reports],
        "total": total,
    }


# ── single report ──


@router.get("/{report_id}", response_model=ReportResponse)
async def get_report_by_id(
    report_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    report = await get_or_404(db, "report", report_id)
    if current_user.role == Role.PATIENT and report.patientId != current_user.id:
        raise HTTPException(status_code=404, detail="Report not found")
    if current_user.role == Role.THERAPIST:
        therapist = await db.therapist.find_unique(where={"userId": current_user.id})
        if not therapist or report.therapistId != therapist.id:
            raise HTTPException(status_code=404, detail="Report not found")
    return ReportResponse.model_validate(report)


# ── update / delete ──


@router.put("/{report_id}", response_model=ReportResponse)
async def update_report_by_id(
    report_id: str,
    data: ReportUpdate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    report = await get_or_404(db, "report", report_id)
    if current_user.role == Role.THERAPIST:
        therapist = await db.therapist.find_unique(where={"userId": current_user.id})
        if not therapist or report.therapistId != therapist.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    updated = await update_report(
        db, report_id, data.model_dump(exclude_none=True)
    )
    return ReportResponse.model_validate(updated)


@router.delete("/{report_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_report_by_id(
    report_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    report = await get_or_404(db, "report", report_id)
    if current_user.role == Role.THERAPIST:
        therapist = await db.therapist.find_unique(where={"userId": current_user.id})
        if not therapist or report.therapistId != therapist.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await delete_report(db, report_id)
