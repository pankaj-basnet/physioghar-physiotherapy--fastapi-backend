import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, Query
from prisma import Prisma
from prisma.enums import Role

from app import (
    get_current_user,
    get_current_user_lenient,
    get_db,
    get_optional_user,
    settings,
)
from app.database import db
from app.services.photo_policy import HIDDEN_STATUSES, is_real_booking
from app.services.prescriptions import (
    ALLOWED_PRESCRIPTION_EXTENSIONS,
    MAX_PRESCRIPTION_SIZE,
    prescription_url,
)
from app.media import (
    InvalidImage,
    is_photo_url,
    is_public_therapist_file,
    photo_token,
    is_immutable_photo_file,
    process_profile_photo,
    thumb_token,
    thumb_url,
)
from app.upload_utils import (
    serve_upload_response,
    validate_upload_file,
    write_upload_file,
)

router = APIRouter(prefix="/uploads", tags=["Uploads"])

UPLOAD_ROOT = Path(settings.upload_dir).resolve()
REPORTS_ROOT = UPLOAD_ROOT / "Reports"
THERAPISTS_ROOT = UPLOAD_ROOT / "Therapists"
PATIENTS_ROOT = UPLOAD_ROOT / "Patients"
APPLICATIONS_ROOT = UPLOAD_ROOT / "TherapistApplications"
EVIDENCE_ROOT = UPLOAD_ROOT / "ComplaintEvidence"
PRESCRIPTIONS_ROOT = UPLOAD_ROOT / "Prescriptions"
MAX_PRESCRIPTIONS_PER_PATIENT = 100

ALLOWED_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
MAX_SIZE = 5 * 1024 * 1024



def _sanitize_id(value: str) -> str:
    safe = Path(value).name
    if safe != value or ".." in value or "/" in value or "\\" in value:
        raise HTTPException(status_code=400, detail="Invalid ID format")
    return safe


def _validate_photo_extension(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_PHOTO_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Only image files are allowed for profile photo")
    return ext


def _process_photo(content: bytes) -> tuple[bytes, bytes]:
    """Re-encode an upload into ``(main, thumb)`` JPEGs, or answer 400."""
    try:
        return process_profile_photo(content)
    except InvalidImage:
        raise HTTPException(
            status_code=400, detail="File content does not match its type"
        )


def _write_photo(directory: Path, main: bytes, thumb: bytes) -> str:
    """Write a photo and its thumbnail under one fresh id; return the photo's
    filename. The id is random, so a URL always means the same bytes -- which
    is what lets clients cache it indefinitely."""
    token = uuid.uuid4().hex
    write_upload_file(directory / f"thumb-{token}.jpg", thumb)
    write_upload_file(directory / f"photo-{token}.jpg", main)
    return f"photo-{token}.jpg"


def _delete_photo_files(directory: Path, root: Path, url: str) -> None:
    """Delete the photo a stored URL points at, and its thumbnail."""
    token = photo_token(url)
    if token is None:
        return
    root_resolved = root.resolve()
    candidates = list(directory.glob(f"photo-{token}.*")) + [
        directory / f"thumb-{token}.jpg"
    ]
    for path in candidates:
        resolved = path.resolve()
        if str(resolved).startswith(str(root_resolved)) and resolved.is_file():
            resolved.unlink(missing_ok=True)


def _ensure_thumb(file_path: Path) -> None:
    """Build a missing ``thumb-<id>.jpg`` from its ``photo-<id>.*``.

    Photos uploaded before thumbnails existed have none. Making it the first
    time it is asked for means they get one without a migration, and a photo
    that is never shown in a list never costs a thumbnail.
    """
    if file_path.exists():
        return
    token = thumb_token(file_path.name)
    if token is None:
        return
    sources = sorted(file_path.parent.glob(f"photo-{token}.*"))
    if not sources:
        return
    try:
        _, thumb = process_profile_photo(sources[0].read_bytes())
        write_upload_file(file_path, thumb)
    except (InvalidImage, OSError):
        return


def _purge_photo_files(directory: Path, root: Path) -> None:
    """Delete every ``photo-*`` / ``thumb-*`` file in ``directory``."""
    root_resolved = root.resolve()
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        resolved = path.resolve()
        if (
            is_immutable_photo_file(path.name)
            and str(resolved).startswith(str(root_resolved))
            and resolved.is_file()
        ):
            resolved.unlink(missing_ok=True)


async def remove_user_photos(db: Prisma, user_id: str) -> None:
    """Delete a user's profile photo files, ahead of deleting their account.

    Deleting the user cascades through the database, but the images are files on
    disk and nothing else would ever remove them: a person who deletes their
    account would leave their face on the server indefinitely. Best effort -- a
    file that cannot be removed must not stop someone deleting their account --
    and photos only: other uploads (a therapist's licence documents) follow
    their own retention.
    """
    try:
        profile = await db.patientprofile.find_unique(where={"userId": user_id})
        if profile is not None:
            _purge_photo_files(PATIENTS_ROOT / profile.id, PATIENTS_ROOT)
        therapist = await db.therapist.find_unique(where={"userId": user_id})
        if therapist is not None:
            _purge_photo_files(THERAPISTS_ROOT / therapist.id, THERAPISTS_ROOT)
    except OSError:
        pass


async def _resolve_therapist(db: Prisma, key: str):
    """Resolve a therapist by Therapist id or User id.

    If the therapist has no Therapist profile row yet (e.g. a pending
    application created via signup), one is created lazily so document/photo
    uploads work for therapists in every status."""
    therapist = await db.therapist.find_unique(where={"id": key})
    if not therapist:
        therapist = await db.therapist.find_unique(where={"userId": key})
    if not therapist:
        user = await db.user.find_unique(where={"id": key})
        if not user:
            return None
        therapist = await db.therapist.create(
            data={
                "userId": user.id,
                "name": user.name or "Therapist",
                "specialty": user.specialty or "General",
                "city": user.city or "Kathmandu",
                "gender": "Male",
                "price": 1000.0,
                "experience": 1,
                "bio": "",
            }
        )
    return therapist


def _validate_application_session(session: str) -> str:
    safe = _sanitize_id(session)
    if len(safe) < 8 or len(safe) > 128:
        raise HTTPException(status_code=400, detail="Invalid upload session")
    return safe


@router.post("/therapist-application")
async def upload_therapist_application(
    files: list[UploadFile] = File(...),
    session: str = Form(""),
):
    """Public endpoint — lets a therapist attach verification documents during signup
    (before an account/therapist record exists). Files are stored under a client-
    generated upload session and returned as URLs to embed in the signup payload."""
    session = _validate_application_session(session or "therapist-application")

    app_dir = APPLICATIONS_ROOT / session
    app_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    if app_dir.is_dir() and sum(1 for _ in app_dir.iterdir()) >= 20:
        raise HTTPException(status_code=429, detail="Too many uploads for this session")

    uploaded: list[dict] = []
    for f in files:
        content = await f.read()
        ext, content = validate_upload_file(f.filename or "file", content)
        filename = f"{uuid.uuid4().hex}{ext}"
        dest = app_dir / filename

        write_upload_file(dest, content)

        uploaded.append(
            {
                "url": f"/api/v1/uploads/applications/{session}/{filename}",
                "fileName": f.filename or f"file{ext}",
                "fileSize": len(content),
            }
        )

    return {"urls": uploaded}


@router.get("/applications/{session}/{filename}")
async def serve_application_file(
    session: str,
    filename: str,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    session = _validate_application_session(session)
    file_path = (APPLICATIONS_ROOT / session / filename).resolve()

    if not file_path.is_relative_to(APPLICATIONS_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    # Authorization: only the owning applicant or an admin may read.
    expected_url = f"/api/v1/uploads/applications/{session}/{filename}"
    verification = await db.verification.find_first(
        where={"documentUrl": expected_url}
    )
    if verification is not None:
        therapist = await db.therapist.find_unique(
            where={"id": verification.therapistId}
        )
        if (
            current_user.role != Role.ADMIN
            and (therapist is None or therapist.userId != current_user.id)
        ):
            raise HTTPException(status_code=403, detail="Access denied")
    elif current_user.role != Role.ADMIN:
        # No verification record: deny non-admins (fail closed).
        raise HTTPException(status_code=403, detail="Access denied")

    return serve_upload_response(file_path, filename)


async def _therapist_may_view_patient_reports(
    db: Prisma, user, patient_user_id: str
) -> bool:
    """A therapist may read a patient's report files only when they have a real
    (non-cancelled) booking with them — mirroring the patient-photo policy.
    Admins and the patient themselves are handled by the caller."""
    therapist = await db.therapist.find_unique(where={"userId": user.id})
    if therapist is None:
        return False
    booked = await db.session.count(
        where={
            "therapistId": therapist.id,
            "patientId": patient_user_id,
            "status": {"notIn": list(HIDDEN_STATUSES)},
        }
    )
    return booked > 0


async def _report_is_shared_with_patient(
    db: Prisma, patient_id: str, filename: str
) -> bool:
    """Whether a report file belongs to a report its patient is allowed to see.

    A therapist can keep a progress card or note private, and the file stays
    reachable by its URL otherwise. No matching report fails closed.
    """
    report = await db.report.find_first(
        where={
            "patientId": patient_id,
            "sharedWithPatient": True,
            "fileUrl": {"contains": f"/api/v1/uploads/{patient_id}/{filename}"},
        }
    )
    return report is not None


@router.get("/{patient_id}/{filename}")
async def serve_file(
    patient_id: str,
    filename: str,
    current_user=Depends(get_optional_user),
    db: Prisma = Depends(get_db),
):
    user = current_user

    if user is None:
        raise HTTPException(status_code=401, detail="Invalid token")

    patient_id = _sanitize_id(patient_id)
    file_path = (REPORTS_ROOT / patient_id / filename).resolve()

    if not file_path.is_relative_to(REPORTS_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    if user.role == Role.PATIENT and user.id != patient_id:
        raise HTTPException(status_code=403, detail="Access denied")
    if user.role == Role.PATIENT and not await _report_is_shared_with_patient(
        db, patient_id, filename
    ):
        # Not "forbidden": for the patient a private report does not exist.
        raise HTTPException(status_code=404, detail="File not found")
    if user.role == Role.THERAPIST and not await _therapist_may_view_patient_reports(
        db, user, patient_id
    ):
        raise HTTPException(status_code=403, detail="Access denied")

    return serve_upload_response(file_path, filename)


@router.get("/therapists/{therapist_id}/{filename}")
async def serve_therapist_file(
    therapist_id: str,
    filename: str,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Photos to any signed-in user; documents to their owner and admins."""
    therapist_id = _sanitize_id(therapist_id)
    file_path = (THERAPISTS_ROOT / therapist_id / filename).resolve()

    if not file_path.is_relative_to(THERAPISTS_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")

    # Checked before the file is looked for, so a refusal cannot reveal whether
    # a document exists. An unknown therapist fails closed.
    if not is_public_therapist_file(file_path.name) and current_user.role != Role.ADMIN:
        owner = await db.therapist.find_unique(where={"id": therapist_id})
        if owner is None or owner.userId != current_user.id:
            raise HTTPException(status_code=403, detail="Access denied")

    _ensure_thumb(file_path)

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return serve_upload_response(file_path, filename)


@router.post("/therapists/{therapist_id}")
async def upload_therapist_file(
    therapist_id: str,
    files: list[UploadFile] = File(...),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    therapist_id = _sanitize_id(therapist_id)

    therapist = await _resolve_therapist(db, therapist_id)
    if not therapist:
        raise HTTPException(status_code=404, detail="Therapist not found")

    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=403, detail="Not authorized")

    therapist_dir = THERAPISTS_ROOT / therapist.id
    therapist_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    urls: list[str] = []
    for f in files:
        content = await f.read()
        ext, content = validate_upload_file(f.filename or "file", content)
        filename = f"{uuid.uuid4().hex}{ext}"
        dest = therapist_dir / filename

        write_upload_file(dest, content)

        original = f.filename or f"file{ext}"
        size = len(content)
        urls.append(f"/api/v1/uploads/therapists/{therapist.id}/{filename}?name={original}&size={size}")

    existing = [u.strip() for u in (therapist.mediaUrls or "").split(",") if u.strip()]
    all_urls = existing + urls
    await db.therapist.update(
        where={"id": therapist.id},
        data={"mediaUrls": ",".join(all_urls)},
    )

    return {"urls": urls, "total": len(all_urls)}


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


@router.post("/therapists/{therapist_id}/documents")
async def upload_therapist_documents(
    therapist_id: str,
    files: list[UploadFile] = File(...),
    documentType: str = Form("Additional document"),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Upload verification documents for a therapist (own profile or admin).

    Files are stored in the same Therapist folder used by the application
    uploads and appended to the therapist's Verification records, so they show
    up alongside the original signup documents in admin review and on the
    therapist profile page."""
    therapist_id = _sanitize_id(therapist_id)

    therapist = await _resolve_therapist(db, therapist_id)
    if not therapist:
        raise HTTPException(status_code=404, detail="Therapist not found")

    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=403, detail="Not authorized")

    if current_user.role == Role.THERAPIST and therapist.userId != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    therapist_dir = THERAPISTS_ROOT / therapist.id
    therapist_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    created: list[dict] = []
    for f in files:
        original = f.filename or "file"
        content = await f.read()
        ext, content = validate_upload_file(original, content)
        filename = f"{uuid.uuid4().hex}{ext}"
        dest = therapist_dir / filename

        write_upload_file(dest, content)

        url = f"/api/v1/uploads/therapists/{therapist.id}/{filename}?name={original}&size={len(content)}"

        record = await db.verification.create(
            data={
                "therapistId": therapist.id,
                "documentType": documentType[:64],
                "documentUrl": url,
                "fileName": original,
                "fileSize": len(content),
                "status": "Pending review",
                "reportedBy": "Admin" if current_user.role == Role.ADMIN else "Therapist",
                "phone": current_user.phone,
            }
        )
        created.append(_document_payload(record))

    return {"documents": created}


@router.post("/therapists/{therapist_id}/photo")
async def upload_therapist_photo(
    therapist_id: str,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Upload a profile photo for a therapist (own profile or admin).

    The photo becomes the first entry in the therapist's mediaUrls, so it is
    served as the avatar everywhere the profile is shown. Works for therapists
    in every status (a missing Therapist profile row is created lazily)."""
    therapist_id = _sanitize_id(therapist_id)

    therapist = await _resolve_therapist(db, therapist_id)
    if not therapist:
        raise HTTPException(status_code=404, detail="Therapist not found")

    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=403, detail="Not authorized")

    if current_user.role == Role.THERAPIST and therapist.userId != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    original = file.filename or "photo"
    _validate_photo_extension(original)

    content = await file.read()
    _, content = validate_upload_file(original, content)
    main, thumb = _process_photo(content)

    therapist_dir = THERAPISTS_ROOT / therapist.id
    therapist_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    filename = _write_photo(therapist_dir, main, thumb)
    url = (
        f"/api/v1/uploads/therapists/{therapist.id}/{filename}"
        f"?name={quote(original)}&size={len(main)}"
    )

    # A new photo replaces the old one. The list used to grow by one entry per
    # upload, each with its file left on disk, and only the first was ever shown.
    existing = [u.strip() for u in (therapist.mediaUrls or "").split(",") if u.strip()]
    stale = [u for u in existing if is_photo_url(u)]
    kept = [u for u in existing if u not in stale]
    for old in stale:
        _delete_photo_files(therapist_dir, THERAPISTS_ROOT, old)
    await db.therapist.update(
        where={"id": therapist.id},
        data={"mediaUrls": ",".join([url] + kept)},
    )

    return {"url": url, "thumbUrl": thumb_url(url)}


@router.delete("/therapists/{therapist_id}/photo")
async def delete_therapist_photo(
    therapist_id: str,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Remove the profile photo for a therapist (own profile or admin).

    Deletes any stored ``photo-*`` file from disk and strips it from the
    therapist's mediaUrls, so the avatar disappears everywhere on the next
    refresh."""
    therapist_id = _sanitize_id(therapist_id)

    therapist = await _resolve_therapist(db, therapist_id)
    if not therapist:
        raise HTTPException(status_code=404, detail="Therapist not found")

    if current_user.role not in (Role.THERAPIST, Role.ADMIN):
        raise HTTPException(status_code=403, detail="Not authorized")

    if current_user.role == Role.THERAPIST and therapist.userId != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    existing = [u.strip() for u in (therapist.mediaUrls or "").split(",") if u.strip()]
    removed = [u for u in existing if is_photo_url(u)]
    kept = [u for u in existing if u not in removed]

    therapist_dir = THERAPISTS_ROOT / therapist.id
    for url in removed:
        _delete_photo_files(therapist_dir, THERAPISTS_ROOT, url)

    await db.therapist.update(
        where={"id": therapist.id},
        data={"mediaUrls": ",".join(kept)},
    )

    return {"success": True, "removed": len(removed)}


# ---------------------------------------------------------------------------
# Patient profile photo
# ---------------------------------------------------------------------------

@router.post("/patients/{patient_id}/photo")
async def upload_patient_photo(
    patient_id: str,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Upload a profile photo for a patient (own profile or admin)."""
    patient_id = _sanitize_id(patient_id)

    profile = await db.patientprofile.find_unique(where={"id": patient_id})
    if not profile:
        profile = await db.patientprofile.find_unique(where={"userId": patient_id})
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    if current_user.role not in (Role.PATIENT, Role.ADMIN):
        raise HTTPException(status_code=403, detail="Not authorized")
    if current_user.role == Role.PATIENT and profile.userId != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    original = file.filename or "photo"
    _validate_photo_extension(original)

    content = await file.read()
    _, content = validate_upload_file(original, content)
    main, thumb = _process_photo(content)

    patient_dir = PATIENTS_ROOT / profile.id
    patient_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    filename = _write_photo(patient_dir, main, thumb)
    url = (
        f"/api/v1/uploads/patients/{profile.id}/{filename}"
        f"?name={quote(original)}&size={len(main)}"
    )

    if profile.photo:
        _delete_photo_files(patient_dir, PATIENTS_ROOT, profile.photo)

    await db.patientprofile.update(
        where={"id": profile.id},
        data={"photo": url},
    )

    return {"url": url, "thumbUrl": thumb_url(url)}


@router.delete("/patients/{patient_id}/photo")
async def delete_patient_photo(
    patient_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Remove the profile photo for a patient (own profile or admin)."""
    patient_id = _sanitize_id(patient_id)

    profile = await db.patientprofile.find_unique(where={"id": patient_id})
    if not profile:
        profile = await db.patientprofile.find_unique(where={"userId": patient_id})
    if not profile:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    if current_user.role not in (Role.PATIENT, Role.ADMIN):
        raise HTTPException(status_code=403, detail="Not authorized")
    if current_user.role == Role.PATIENT and profile.userId != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    if profile.photo:
        _delete_photo_files(PATIENTS_ROOT / profile.id, PATIENTS_ROOT, profile.photo)

    await db.patientprofile.update(
        where={"id": profile.id},
        data={"photo": None},
    )

    return {"success": True}


async def _may_view_patient_photo(db: Prisma, user, profile_id: str) -> bool:
    """Who may see a patient's photo: the patient, an admin, and a therapist who
    has a real booking with them -- not a cancelled one, not an unpaid hold.

    Any signed-in user could fetch it before, given the URL. A patient's face is
    personal in a way a therapist's public profile photo is not, and the only
    therapists with a reason to see it are the ones the patient has booked --
    the same ones who are already shown their name and phone number.
    """
    if user.role == Role.ADMIN:
        return True
    profile = await db.patientprofile.find_unique(where={"id": profile_id})
    if profile is None:
        return False
    if user.id == profile.userId:
        return True
    if user.role == Role.THERAPIST:
        therapist = await db.therapist.find_unique(where={"userId": user.id})
        if therapist is not None:
            booked = await db.session.count(
                where={
                    "therapistId": therapist.id,
                    "patientId": profile.userId,
                    "status": {"notIn": list(HIDDEN_STATUSES)},
                }
            )
            return booked > 0
    return False


@router.get("/patients/{patient_id}/{filename}")
async def serve_patient_file(
    patient_id: str,
    filename: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Serve patient profile files to the patient, an admin, or a therapist who
    has a booking with them."""
    patient_id = _sanitize_id(patient_id)
    file_path = (PATIENTS_ROOT / patient_id / filename).resolve()

    if not file_path.is_relative_to(PATIENTS_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")

    if not await _may_view_patient_photo(db, current_user, patient_id):
        raise HTTPException(status_code=403, detail="Access denied")

    _ensure_thumb(file_path)

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return serve_upload_response(file_path, filename)


# ---------------------------------------------------------------------------
# Complaint evidence uploads — session-based, same pattern as therapist-application
# ---------------------------------------------------------------------------
@router.post("/complaint-evidence")
async def upload_complaint_evidence(
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
):
    if current_user.role != Role.PATIENT:
        raise HTTPException(
            status_code=403,
            detail="Only patients can upload refund evidence",
        )

    name = file.filename or "evidence"
    if Path(name).suffix.lower() not in ALLOWED_PHOTO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Please upload a JPG, PNG or PDF file",
        )

    content = await file.read()
    if len(content) > MAX_SIZE:
        raise HTTPException(
            status_code=413,
            detail="The file must be 5 MB or smaller",
        )

    ext, content = validate_upload_file(name, content)

    # The GET route uses this path segment as the evidence folder.
    owner_id = _validate_application_session(current_user.id)
    evidence_dir = EVIDENCE_ROOT / owner_id
    evidence_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    if sum(1 for _ in evidence_dir.iterdir()) >= 20:
        raise HTTPException(status_code=429, detail="Too many evidence files uploaded")

    filename = f"{uuid.uuid4().hex}{ext}"
    write_upload_file(evidence_dir / filename, content)

    return {
        "url": f"/api/v1/uploads/evidence/{owner_id}/{filename}",
        "fileName": name[:255],
        "fileSize": len(content),
    }

@router.get("/evidence/{owner_id}/{filename}")
async def serve_evidence_file(
    owner_id: str,
    filename: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    
    owner_id = _validate_application_session(owner_id)
    filename = _sanitize_id(filename)

    expected_url = f"/api/v1/uploads/evidence/{owner_id}/{filename}"

    complaint = await db.complaint.find_first(
        where={"evidenceUrls": {"contains": expected_url}}
    )
    refund = await db.refund.find_first(
        where={"evidenceUrl": expected_url}
    )

    is_patient_owner = (
        current_user.role == Role.PATIENT
        and current_user.id == owner_id
    )
    owns_complaint_evidence = (
        complaint is not None
        and complaint.complainantId == current_user.id
    )
    owns_refund_evidence = (
        refund is not None
        and refund.patientId == current_user.id
    )

    if current_user.role != Role.ADMIN and not (
        is_patient_owner
        or owns_complaint_evidence
        or owns_refund_evidence
    ):
        raise HTTPException(status_code=403, detail="Access denied")

    file_path = (EVIDENCE_ROOT / owner_id / filename).resolve()
    if not file_path.is_relative_to(EVIDENCE_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return serve_upload_response(file_path, filename)
# ---------------------------------------------------------------------------
# Prescriptions attached while booking a visit
# ---------------------------------------------------------------------------

@router.post("/prescriptions")
async def upload_prescription(
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
):
    """Store a patient's prescription and return the link to book with."""
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=403, detail="Only patients can upload prescriptions")

    name = file.filename or "prescription"
    if Path(name).suffix.lower() not in ALLOWED_PRESCRIPTION_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Please upload a JPG, PNG or PDF file")
    content = await file.read()
    if len(content) > MAX_PRESCRIPTION_SIZE:
        raise HTTPException(status_code=413, detail="The file must be 5 MB or smaller")
    ext, content = validate_upload_file(name, content)

    owner_id = _sanitize_id(current_user.id)
    directory = PRESCRIPTIONS_ROOT / owner_id
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sum(1 for _ in directory.iterdir()) >= MAX_PRESCRIPTIONS_PER_PATIENT:
        raise HTTPException(status_code=429, detail="Too many prescriptions uploaded")

    filename = f"{uuid.uuid4().hex}{ext}"
    write_upload_file(directory / filename, content)
    return {
        "url": prescription_url(owner_id, filename),
        "fileName": name[:255],
        "fileSize": len(content),
    }


async def _may_view_prescription(db: Prisma, user, owner_id: str, url: str) -> bool:
    if user.role == Role.ADMIN or user.id == owner_id:
        return True
    if user.role != Role.THERAPIST:
        return False
    therapist = await db.therapist.find_unique(where={"userId": user.id})
    if therapist is None:
        return False
    session = await db.session.find_first(
        where={"therapistId": therapist.id, "prescriptionUrl": url}
    )
    return session is not None and is_real_booking(session.status)


@router.get("/prescriptions/{owner_id}/{filename}")
async def serve_prescription(
    owner_id: str,
    filename: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Medical record: the patient, their booked therapist, and admins only."""
    owner_id = _sanitize_id(owner_id)
    filename = _sanitize_id(filename)

    # Checked before the file is looked for, so a refusal cannot reveal
    # whether a file exists.
    url = prescription_url(owner_id, filename)
    if not await _may_view_prescription(db, current_user, owner_id, url):
        raise HTTPException(status_code=403, detail="Access denied")

    file_path = (PRESCRIPTIONS_ROOT / owner_id / filename).resolve()
    if not file_path.is_relative_to(PRESCRIPTIONS_ROOT.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return serve_upload_response(file_path, filename)
