"""The therapist's bio and portfolio: certifications, work photos, documents.

Database work for SCRUM-150. The rules (limits, lists, errors) are in
``portfolio_rules``; the routes in ``routers/therapist_portfolio``. Files are
written under ``root / therapist_id`` (the ``Therapists`` upload folder).
"""

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from prisma import Prisma

from app.clock import nepal_today
from app.logging_config import logger
from app.media import InvalidImage, process_profile_photo, work_thumb_url
from app.services import portfolio_rules as rules
from app.upload_utils import validate_upload_file, write_upload_file

PENDING = "Pending review"
VERIFIED = "Verified"
REJECTED = "Rejected"
CERTIFICATION_VERDICTS = (PENDING, VERIFIED, REJECTED)


# ── What the clients read ──────────────────────────────────────────────────


def limits() -> dict:
    return {
        "bioMax": rules.BIO_MAX,
        "headlineMax": rules.HEADLINE_MAX,
        "experienceMax": rules.EXPERIENCE_MAX,
        "specialtiesMax": rules.SPECIALTIES_MAX,
        "workPhotosMax": rules.WORK_PHOTOS_MAX,
        "certificationsMax": rules.CERTIFICATIONS_MAX,
        "fileMaxBytes": rules.FILE_MAX_BYTES,
    }


def options() -> dict:
    return {
        "specialties": [
            {"key": label, "label": label, "labelNe": label_ne}
            for label, label_ne in rules.SPECIALTIES
        ],
        "languages": [
            {"code": code, "label": label, "labelNe": label_ne}
            for code, label, label_ne in rules.LANGUAGES
        ],
        "documentSlots": [
            {"slot": slot, "required": required}
            for slot, (_, required) in rules.DOCUMENT_SLOTS.items()
        ],
        "limits": limits(),
    }


def document_payload(v) -> dict:
    return {
        "id": v.id,
        "slot": rules.document_slot(v),
        "documentType": v.documentType,
        "documentUrl": v.documentUrl,
        "fileName": v.fileName,
        "fileSize": v.fileSize,
        "status": v.status,
        "note": getattr(v, "note", None),
        "uploadedAt": getattr(v, "uploaded", None),
    }


def current_documents(verifications) -> list:
    """The rows a therapist sees: a document that a newer one took over is not
    listed (admins keep it, and its file, for a while)."""
    return [v for v in verifications if getattr(v, "supersededAt", None) is None]


def document_slots(verifications) -> list[dict]:
    """The four slots of the portfolio with what is in each.

    A therapist approved before the slots existed may have none of the three
    required documents; that is shown, not enforced.
    """
    by_slot: dict[str, list] = {}
    for v in sorted(current_documents(verifications), key=lambda v: v.createdAt, reverse=True):
        slot = rules.document_slot(v)
        if slot:
            by_slot.setdefault(slot, []).append(v)
    result = []
    for slot, (_, required) in rules.DOCUMENT_SLOTS.items():
        rows = by_slot.get(slot, [])
        active = next((v for v in rows if v.status == VERIFIED), None)
        result.append(
            {
                "slot": slot,
                "required": required,
                "document": document_payload(rows[0]) if rows else None,
                "activeDocument": document_payload(active) if active else None,
            }
        )
    return result


def certification_payload(c) -> dict:
    return {
        "id": c.id,
        "title": c.title,
        "issuer": c.issuer,
        "year": c.year,
        "fileUrl": c.fileUrl,
        "fileName": c.fileName,
        "fileSize": c.fileSize,
        "showOnPublicProfile": c.showOnPublicProfile,
        "status": c.status,
        "note": c.note,
    }


def work_photo_payload(w) -> dict:
    return {"id": w.id, "url": w.url, "thumbUrl": work_thumb_url(w.url), "position": w.position}


async def certifications_of(db: Prisma, therapist_id: str) -> list:
    return await db.therapistcertification.find_many(
        where={"therapistId": therapist_id}, order={"createdAt": "asc"}
    )


async def work_photos_of(db: Prisma, therapist_id: str) -> list:
    return await db.therapistworkphoto.find_many(
        where={"therapistId": therapist_id},
        order=[{"position": "asc"}, {"createdAt": "asc"}],
    )


async def profile_extras(db: Prisma, therapist, verifications) -> dict:
    """The portfolio part of ``GET /therapists/me/profile``."""
    return {
        "headline": getattr(therapist, "headline", None) or None,
        "specialties": rules.effective_specialties(
            getattr(therapist, "specialties", None), therapist.specialty
        ),
        "languages": list(getattr(therapist, "languages", None) or []),
        "certifications": [
            certification_payload(c) for c in await certifications_of(db, therapist.id)
        ],
        "workPhotos": [work_photo_payload(w) for w in await work_photos_of(db, therapist.id)],
        "workPhotoConsent": getattr(therapist, "workPhotoConsentAt", None) is not None,
        "documentSlots": document_slots(verifications),
        "limits": limits(),
    }


async def public_extras(db: Prisma, therapist) -> dict:
    """What a patient sees on a therapist's profile besides the columns:
    verified or not, the certifications they chose to show (never the file),
    and the work photos."""
    user = await db.user.find_unique(where={"id": therapist.userId})
    certifications = await db.therapistcertification.find_many(
        where={"therapistId": therapist.id, "showOnPublicProfile": True},
        order={"createdAt": "asc"},
    )
    return {
        "verified": user is not None and user.status == "APPROVED",
        "certifications": [
            {
                "id": c.id,
                "title": c.title,
                "issuer": c.issuer,
                "year": c.year,
                "verified": c.status == VERIFIED,
            }
            for c in certifications
        ],
        "workPhotos": [
            {"id": w.id, "url": w.url, "thumbUrl": work_thumb_url(w.url)}
            for w in await work_photos_of(db, therapist.id)
        ],
    }


# ── Files ──────────────────────────────────────────────────────────────────


def _file_path(root: Path, therapist_id: str, url: str) -> Path | None:
    """The file a stored URL points at, if it is inside the therapist's folder."""
    name = Path(urlsplit(url).path).name
    path = (root / therapist_id / name).resolve()
    return path if path.is_relative_to(root.resolve()) else None


def delete_file(root: Path, therapist_id: str, url: str | None) -> None:
    """Best effort: a file that cannot be removed must not fail the request."""
    if not url:
        return
    path = _file_path(root, therapist_id, url)
    try:
        if path is not None and path.is_file():
            path.unlink()
    except OSError:
        logger.warning("Could not delete %s", path)


def _store_file(root: Path, therapist_id: str, ext: str, content: bytes, name: str) -> str:
    filename = f"{uuid.uuid4().hex}{ext}"
    write_upload_file(root / therapist_id / filename, content)
    return (
        f"/api/v1/uploads/therapists/{therapist_id}/{filename}"
        f"?name={quote(name)}&size={len(content)}"
    )


def checked_upload(filename: str, content: bytes, allowed=rules.DOCUMENT_EXTENSIONS) -> str:
    """Type, size (5 MB) and magic bytes of an upload; the extension."""
    ext = rules.check_file_name_and_size(filename, len(content), allowed)
    validate_upload_file(filename, content)
    return ext


# ── Documents ──────────────────────────────────────────────────────────────


async def replace_document(
    db: Prisma, therapist, root: Path, slot: str, *, filename: str, content: bytes, phone: str | None
):
    """Add a file to a document slot, as the first upload or a replacement.

    The new row waits for review. A verified file of the slot stays the valid
    one until the new one is verified; files of the slot that were never
    verified (waiting or rejected) are simply taken over. Never touches the
    account's status.
    """
    document_type, _ = rules.DOCUMENT_SLOTS[slot]
    ext = checked_upload(filename, content)
    url = _store_file(root, therapist.id, ext, content, filename)

    earlier = await db.verification.find_many(
        where={"therapistId": therapist.id, "supersededAt": None}
    )
    row = await db.verification.create(
        data={
            "therapistId": therapist.id,
            "documentType": document_type,
            "slot": slot,
            "documentUrl": url,
            "fileName": filename[:255],
            "fileSize": len(content),
            "status": PENDING,
            "reportedBy": "Therapist",
            "phone": phone,
        }
    )
    stale = [v.id for v in earlier if rules.document_slot(v) == slot and v.status != VERIFIED]
    if stale:
        await db.verification.update_many(
            where={"id": {"in": stale}}, data={"supersededAt": datetime.now(timezone.utc)}
        )
    await purge_superseded_documents(db, root)
    return row


async def purge_superseded_documents(db: Prisma, root: Path, batch: int = 50) -> None:
    """Delete the files of documents replaced more than 30 days ago.

    An opportunistic sweep, run when a document is uploaded: there is no
    scheduler. The row stays (admins keep the history); its file link is cleared.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=rules.SUPERSEDED_RETENTION_DAYS)
    try:
        rows = await db.verification.find_many(
            where={"supersededAt": {"lt": cutoff}, "documentUrl": {"not": None}}, take=batch
        )
        for v in rows:
            delete_file(root, v.therapistId, v.documentUrl)
            await db.verification.update(where={"id": v.id}, data={"documentUrl": None})
    except Exception:
        logger.exception("Superseded document sweep failed")


async def supersede_older_documents(db: Prisma, verified) -> None:
    """A document of a slot was verified: the earlier files of that slot are
    taken over by it."""
    slot = rules.document_slot(verified)
    if slot is None:
        return
    rows = await db.verification.find_many(
        where={"therapistId": verified.therapistId, "supersededAt": None, "id": {"not": verified.id}}
    )
    older = [
        v.id
        for v in rows
        if rules.document_slot(v) == slot and v.createdAt < verified.createdAt
    ]
    if older:
        await db.verification.update_many(
            where={"id": {"in": older}}, data={"supersededAt": datetime.now(timezone.utc)}
        )


# ── Certifications ─────────────────────────────────────────────────────────


def _clean_text(value: str | None, field: str) -> str:
    text = " ".join((value or "").split())
    if not text:
        raise rules.fail(422, "REQUIRED", "This field is required.", field)
    if len(text) > rules.CERT_TEXT_MAX:
        raise rules.fail(
            422, "TOO_LONG", f"Keep it to {rules.CERT_TEXT_MAX} characters.", field
        )
    rules.check_no_contact_details(text, field)
    return text


def _clean_year(raw) -> int | None:
    if raw in (None, ""):
        return None
    try:
        year = int(str(raw).strip())
    except ValueError:
        raise rules.fail(422, "CERT_YEAR", "Enter a year such as 2020.", "year")
    # Nepal's calendar year, not the server's (UTC lags it for six hours).
    if not rules.CERT_YEAR_MIN <= year <= nepal_today().year:
        raise rules.fail(
            422,
            "CERT_YEAR",
            f"Enter a year between {rules.CERT_YEAR_MIN} and {nepal_today().year}.",
            "year",
        )
    return year


def checked_certification_fields(raw: dict) -> dict:
    """Validate the fields present in ``raw`` (title, issuer, year,
    showOnPublicProfile); absent ones are not part of the result."""
    clean: dict = {}
    if "title" in raw:
        clean["title"] = _clean_text(raw["title"], "title")
    if "issuer" in raw:
        clean["issuer"] = _clean_text(raw["issuer"], "issuer")
    if "year" in raw:
        clean["year"] = _clean_year(raw["year"])
    if "showOnPublicProfile" in raw:
        clean["showOnPublicProfile"] = bool(raw["showOnPublicProfile"])
    return clean


async def _check_not_duplicate(db: Prisma, therapist_id: str, fields: dict, own_id: str | None = None):
    where: dict = {
        "therapistId": therapist_id,
        "title": {"equals": fields["title"], "mode": "insensitive"},
        "issuer": {"equals": fields["issuer"], "mode": "insensitive"},
        "year": fields.get("year"),
    }
    if own_id:
        where["id"] = {"not": own_id}
    if await db.therapistcertification.find_first(where=where) is not None:
        raise rules.fail(
            409, "CERT_DUPLICATE", "You already added this certification.", "title"
        )


async def create_certification(
    db: Prisma,
    therapist,
    root: Path,
    fields: dict,
    upload: tuple[str, bytes] | None,
):
    """``fields`` is checked, with title and issuer present."""
    if await db.therapistcertification.count(where={"therapistId": therapist.id}) >= rules.CERTIFICATIONS_MAX:
        raise rules.fail(
            409,
            "CERT_LIMIT",
            f"You can add up to {rules.CERTIFICATIONS_MAX} certifications.",
        )
    await _check_not_duplicate(db, therapist.id, fields)
    data = {"therapistId": therapist.id, "showOnPublicProfile": True, **fields}
    if upload:
        name, content = upload
        ext = checked_upload(name, content)
        data["fileUrl"] = _store_file(root, therapist.id, ext, content, name)
        data["fileName"] = name[:255]
        data["fileSize"] = len(content)
    return await db.therapistcertification.create(data=data)


async def find_own_certification(db: Prisma, therapist_id: str, certification_id: str):
    cert = await db.therapistcertification.find_first(
        where={"id": certification_id, "therapistId": therapist_id}
    )
    if cert is None:
        raise rules.fail(404, "NOT_FOUND", "Certification not found.")
    return cert


async def update_certification(
    db: Prisma,
    therapist,
    root: Path,
    cert,
    fields: dict,
    upload: tuple[str, bytes] | None,
):
    """Change what was sent. A different title, issuer, year or file puts the
    certification back in review; only the public switch does not."""
    changes = {k: v for k, v in fields.items() if getattr(cert, k) != v}
    merged = {"title": cert.title, "issuer": cert.issuer, "year": cert.year, **fields}
    if {"title", "issuer", "year"} & changes.keys():
        await _check_not_duplicate(db, therapist.id, merged, own_id=cert.id)
    old_url = None
    if upload:
        name, content = upload
        ext = checked_upload(name, content)
        old_url = cert.fileUrl
        changes.update(
            fileUrl=_store_file(root, therapist.id, ext, content, name),
            fileName=name[:255],
            fileSize=len(content),
        )
    if set(changes) - {"showOnPublicProfile"}:
        changes.update(status=PENDING, note=None)
    if not changes:
        return cert
    updated = await db.therapistcertification.update(where={"id": cert.id}, data=changes)
    delete_file(root, therapist.id, old_url)
    return updated


async def delete_certification(db: Prisma, therapist, root: Path, cert) -> None:
    await db.therapistcertification.delete(where={"id": cert.id})
    delete_file(root, therapist.id, cert.fileUrl)


async def set_certification_status(db: Prisma, therapist_id: str, certification_id: str, status: str, note):
    cert = await find_own_certification(db, therapist_id, certification_id)
    return await db.therapistcertification.update(
        where={"id": cert.id},
        data={"status": status, "note": (note or "").strip() or None},
    )


# ── Work photos ────────────────────────────────────────────────────────────


async def add_work_photo(
    db: Prisma, therapist, root: Path, *, filename: str, content: bytes, consent: bool
):
    """Re-encode (EXIF stripped) and store a work photo, live at once.

    Needs the therapist's confirmation that no patient is shown without their
    consent, given once and remembered. The count is checked under a row lock,
    so two uploads cannot both take the last place.
    """
    if not consent and getattr(therapist, "workPhotoConsentAt", None) is None:
        raise rules.fail(
            422,
            "WORK_PHOTO_CONSENT",
            "Confirm that no patient appears in your photos without their consent.",
            "consent",
        )
    rules.check_file_name_and_size(filename, len(content), rules.IMAGE_EXTENSIONS)
    validate_upload_file(filename, content)
    try:
        main, thumb = process_profile_photo(content)
    except InvalidImage:
        raise rules.fail(400, "FILE_CONTENT", "File content does not match its type", "file")

    token = uuid.uuid4().hex
    folder = root / therapist.id
    url = f"/api/v1/uploads/therapists/{therapist.id}/work-{token}.jpg"
    async with db.tx() as tx:
        await tx.query_raw('SELECT "id" FROM "Therapist" WHERE "id" = $1 FOR UPDATE', therapist.id)
        existing = await tx.therapistworkphoto.find_many(where={"therapistId": therapist.id})
        if len(existing) >= rules.WORK_PHOTOS_MAX:
            raise rules.fail(
                409,
                "WORK_PHOTO_LIMIT",
                f"You can add up to {rules.WORK_PHOTOS_MAX} work photos",
            )
        write_upload_file(folder / f"work-thumb-{token}.jpg", thumb)
        write_upload_file(folder / f"work-{token}.jpg", main)
        try:
            row = await tx.therapistworkphoto.create(
                data={
                    "therapistId": therapist.id,
                    "url": url,
                    "position": max((w.position for w in existing), default=-1) + 1,
                }
            )
            if consent and getattr(therapist, "workPhotoConsentAt", None) is None:
                await tx.therapist.update(
                    where={"id": therapist.id},
                    data={"workPhotoConsentAt": datetime.now(timezone.utc)},
                )
        except Exception:
            delete_file(root, therapist.id, url)
            delete_file(root, therapist.id, work_thumb_url(url))
            raise
    return row


async def remove_work_photo(db: Prisma, therapist_id: str, root: Path, photo_id: str) -> None:
    """Delete a work photo (its files too); 404 when it is not this therapist's."""
    photo = await db.therapistworkphoto.find_first(
        where={"id": photo_id, "therapistId": therapist_id}
    )
    if photo is None:
        raise rules.fail(404, "NOT_FOUND", "Photo not found.")
    await db.therapistworkphoto.delete(where={"id": photo.id})
    delete_file(root, therapist_id, photo.url)
    delete_file(root, therapist_id, work_thumb_url(photo.url))


# ── Name change ────────────────────────────────────────────────────────────


async def notify_admin_of_name_change(db: Prisma, therapist, old_name: str, new_name: str) -> None:
    """The licence and ID carry a legal name, so an admin is told when a
    verified therapist changes theirs."""
    from app.services.notification import log_admin_notification

    await log_admin_notification(
        db,
        category="therapist",
        message=f"Therapist **{old_name}** changed their name to **{new_name}**",
        action_type="therapist",
        action_id=therapist.id,
    )
