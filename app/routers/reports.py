import uuid
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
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
from app.models.report import ReportTherapist
from app.services.report import (
    NOTE,
    PROGRESS_CARD,
    get_session_reports,
    session_report_payload,
)
from app.upload_utils import validate_upload_file, write_upload_file

router = APIRouter(prefix="/reports", tags=["Reports"])

REPORTS_ROOT = Path(settings.upload_dir).resolve() / "Reports"

MAX_NOTES_LENGTH = 500
CARD_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}
NOTE_TITLE = "Session notes"
CARD_TITLE = "Progress card"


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

        # resolve therapistId from the current user
        therapist = await db.therapist.find_unique(where={"userId": current_user.id})
        if not sessionId:
            raise HTTPException(
                status_code=400,
                detail="A session is required to upload a patient report",
            )
        session = await db.session.find_unique(where={"id": sessionId})

        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")

        if session.status != "COMPLETED":
            raise HTTPException(
                status_code=409,
                detail="Patient reports can only be shared after the visit is completed",
            )

        if session.patientId != patientId:
            raise HTTPException(
                status_code=400,
                detail="Patient does not belong to this visit")

        if current_user.role == Role.THERAPIST:
            if therapist is None:
                raise HTTPException(status_code=403)

            if session.therapistId != therapist.id:
                raise HTTPException(
                    status_code=403,
                    detail="This visit belongs to another therapist",
                )

        urls = await _save_files(patientId, files)
        fileUrl = urls[0] if len(urls) == 1 else ",".join(urls) if urls else None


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


# ── progress card and notes for one completed session ──


def _report_response(report) -> ReportResponse:
    """A report with the therapist who filed it, when the relation is loaded."""
    response = ReportResponse.model_validate(report)
    therapist = getattr(report, "therapist", None)
    if therapist is not None:
        response.therapist = ReportTherapist.model_validate(therapist)
    return response


async def _own_session(db: Prisma, current_user, session_id: str):
    """The session and therapist, when it is this therapist's own visit."""
    if current_user.role != Role.THERAPIST:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the therapist of a visit can use its notes and progress card",
        )
    therapist = await db.therapist.find_unique(where={"userId": current_user.id})
    session = await db.session.find_unique(where={"id": session_id})
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if therapist is None or session.therapistId != therapist.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This visit belongs to another therapist",
        )
    return session, therapist


def _validate_card(card: UploadFile, content: bytes) -> tuple[str, str]:
    """``(extension, display name)`` of an acceptable progress card, or 400/413."""
    original = Path(card.filename or "card").name
    if Path(original).suffix.lower() not in CARD_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload a JPG, PNG or PDF file",
        )
    ext, _ = validate_upload_file(original, content)
    return ext, original[:255]


def _delete_report_file(url: str | None) -> None:
    """Remove the file a stored report URL points at. Best effort."""
    if not url:
        return
    parts = url.split("?", 1)[0].strip("/").split("/")
    if len(parts) < 2:
        return
    try:
        path = (REPORTS_ROOT / parts[-2] / parts[-1]).resolve()
        if path.is_relative_to(REPORTS_ROOT.resolve()) and path.is_file():
            path.unlink()
    except OSError:
        pass


@router.get("/session/{session_id}")
async def get_session_report(
    session_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The notes and progress card of one of the therapist's own visits, for the
    edit screen. Empty values when nothing is saved yet."""
    await _own_session(db, current_user, session_id)
    note, card = await get_session_reports(db, session_id)
    return session_report_payload(session_id, note, card)


@router.put("/session/{session_id}")
async def save_session_report(
    session_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    notes: str | None = Form(default=None, max_length=MAX_NOTES_LENGTH),
    share: bool = Form(default=True),
    card: UploadFile | None = File(default=None),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Save the session notes and/or progress card of a completed visit.

    One ``NOTE`` and one ``PROGRESS_CARD`` report per session: saving again
    overwrites. ``notes`` left out keeps the saved notes and a blank ``notes``
    removes them; ``card`` left out keeps the saved card. ``share`` decides
    whether the patient sees both. The patient is told only when something
    shared is new or changed, not when ``share`` is merely switched.
    """
    session, therapist = await _own_session(db, current_user, session_id)
    if session.status != "COMPLETED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Notes and a progress card can be added once the visit is completed",
        )

    card_bytes: bytes | None = None
    card_ext = card_name = ""
    if card is not None and (card.filename or "") != "":
        card_bytes = await card.read()
        card_ext, card_name = _validate_card(card, card_bytes)

    note_row, card_row = await get_session_reports(db, session_id)

    # An empty form field reads as "not sent" to FastAPI, but an empty notes box
    # is how the app asks for the notes to be removed.
    notes_sent = "notes" in await request.form()
    new_notes = (notes or "").strip() if notes_sent else None
    final_notes = (note_row.content if note_row else "") if new_notes is None else new_notes
    if not final_notes and card_row is None and card_bytes is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Add notes or a progress card to save",
        )

    base = {
        "patientId": session.patientId,
        "therapistId": therapist.id,
        "sessionId": session_id,
    }

    # ── notes ──
    notes_changed = False
    if final_notes:
        notes_changed = note_row is None or note_row.content != final_notes
        if note_row is None:
            note_row = await db.report.create(
                data={
                    **base,
                    "kind": NOTE,
                    "title": NOTE_TITLE,
                    "content": final_notes,
                    "sharedWithPatient": share,
                }
            )
        elif notes_changed or note_row.sharedWithPatient != share:
            note_row = await db.report.update(
                where={"id": note_row.id},
                data={"content": final_notes, "sharedWithPatient": share},
            )
    elif note_row is not None:
        await db.report.delete(where={"id": note_row.id})
        note_row = None

    if new_notes is not None and (notes_changed or not final_notes):
        # Keep the visit's own notes in step. A cleared note only clears the
        # visit's when there is something there to clear.
        if final_notes:
            await db.session.update(
                where={"id": session_id}, data={"notes": final_notes}
            )
        elif getattr(session, "notes", None):
            await db.session.update(where={"id": session_id}, data={"notes": None})

    # ── progress card ──
    card_changed = card_bytes is not None
    old_card_url = None
    if card_bytes is not None:
        patient_dir = REPORTS_ROOT / _sanitize_id(session.patientId)
        filename = f"{uuid.uuid4().hex}{card_ext}"
        write_upload_file(patient_dir / filename, card_bytes)
        url = (
            f"/api/v1/uploads/{session.patientId}/{filename}"
            f"?name={quote(card_name)}&size={len(card_bytes)}"
        )
        file_data = {
            "fileUrl": url,
            "fileName": card_name,
            "fileSize": len(card_bytes),
            "sharedWithPatient": share,
        }
        if card_row is None:
            card_row = await db.report.create(
                data={
                    **base,
                    "kind": PROGRESS_CARD,
                    "title": CARD_TITLE,
                    "content": "",
                    **file_data,
                }
            )
        else:
            old_card_url = card_row.fileUrl
            card_row = await db.report.update(
                where={"id": card_row.id}, data=file_data
            )
    elif card_row is not None and card_row.sharedWithPatient != share:
        card_row = await db.report.update(
            where={"id": card_row.id}, data={"sharedWithPatient": share}
        )

    if old_card_url and old_card_url != card_row.fileUrl:
        _delete_report_file(old_card_url)

    if share and (card_changed or notes_changed):
        announced = card_row if card_changed else note_row
        background_tasks.add_task(
            notify_report_uploaded,
            db,
            announced.id,
            patient_user_id=session.patientId,
            title=CARD_TITLE if card_changed else NOTE_TITLE,
            therapist_name=getattr(therapist, "name", "") or "",
        )

    return session_report_payload(session_id, note_row, card_row)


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
    # A patient only sees what the therapist chose to share; a therapist or
    # admin reading the record sees every row.
    reports, _ = await get_reports_for_patient(
        db, pid, **pagination, shared_only=current_user.role == Role.PATIENT
    )
    return [_report_response(r) for r in reports]


# ── list reports for therapist (all their patients) ──


@router.get("/therapist")
async def list_therapist_reports(
    patientId: str | None = None,
    kind: Literal["PROGRESS_CARD", "NOTE", "FILE"] | None = None,
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    reports, total = await get_reports_for_therapist(
        db, current_user.id, **pagination, patient_id=patientId, kind=kind
    )

    def _report_to_dict(r):
        return {
            "id": r.id,
            "patientId": r.patientId,
            "sessionId": r.sessionId,
            "title": r.title,
            "content": r.content or "",
            "fileUrl": r.fileUrl,
            "kind": r.kind,
            "sharedWithPatient": r.sharedWithPatient,
            "fileName": r.fileName,
            "fileSize": r.fileSize,
            "patient": r.patient.name if r.patient else "Unknown",
            "files": [u.strip() for u in r.fileUrl.split(",") if u.strip()] if r.fileUrl else [],
            "date": f"{r.createdAt.day} {r.createdAt.strftime('%b')}",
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
    if current_user.role == Role.PATIENT and (
        report.patientId != current_user.id or not report.sharedWithPatient
    ):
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
