from app.services.phone import set_user_phone, validate_phone_input
from app.services.therapist_requirements import (
    REJECTED_DOCUMENT_STATUS,
    counted_document_types,
    incomplete_error,
    missing_requirements,
    requirement_messages,
)
from prisma import Prisma


def _document_view(v) -> dict:
    """A stored document as the pending-verification screen shows it."""
    uploaded = getattr(v, "uploaded", None) or getattr(v, "createdAt", None)
    return {
        "id": v.id,
        "documentType": v.documentType,
        "documentUrl": v.documentUrl,
        "fileName": v.fileName,
        "fileSize": getattr(v, "fileSize", None),
        # Pending review / Verified / Rejected, as the admin set it.
        "status": v.status,
        "note": getattr(v, "note", None),
        "uploadedAt": uploaded.isoformat() if hasattr(uploaded, "isoformat") else None,
    }


async def get_application_status(db: Prisma, user_id: str) -> dict:
    """Get therapist application status with reviewer feedback.

    ``status`` and ``feedback`` are the original fields. SCRUM-136 added, all
    defaulted so an older client keeps working: ``verificationStatus`` (the
    account's PENDING/APPROVED/REJECTED, which is what gates the API),
    ``documents`` with their review state, ``note`` (the admin's rejection
    note), ``isComplete`` and what is ``missing``.
    """
    user = await db.user.find_unique(where={"id": user_id})
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    verification_status = getattr(user, "status", None) or "PENDING"
    if not therapist:
        missing = missing_requirements(
            phone=getattr(user, "phone", None),
            city=getattr(user, "city", None),
            document_types=[],
        )
        return {
            "status": "INCOMPLETE",
            "feedback": [],
            "verificationStatus": verification_status,
            "documents": [],
            "note": None,
            "isComplete": not missing,
            "missing": missing,
            "missingMessages": requirement_messages(missing),
        }

    feedback_records = await db.therapistapplicationfeedback.find_many(
        where={"therapistId": therapist.id},
        order={"createdAt": "desc"},
    )
    verifications = await db.verification.find_many(
        where={"therapistId": therapist.id},
        order={"createdAt": "desc"},
    )

    missing = missing_requirements(
        phone=getattr(user, "phone", None),
        city=therapist.city or getattr(user, "city", None),
        document_types=counted_document_types(verifications),
    )
    # The most recent rejection note on a document the admin turned down.
    note = next(
        (
            v.note
            for v in verifications
            if v.status == REJECTED_DOCUMENT_STATUS and (getattr(v, "note", None) or "").strip()
        ),
        None,
    )

    return {
        "status": therapist.applicationStatus.value if hasattr(therapist.applicationStatus, 'value') else str(therapist.applicationStatus),
        "feedback": [
            {"section": f.section, "message": f.message}
            for f in feedback_records
        ],
        "verificationStatus": verification_status,
        "documents": [_document_view(v) for v in verifications],
        "note": note,
        "isComplete": not missing,
        "missing": missing,
        "missingMessages": requirement_messages(missing),
    }


def _submitted_documents(data: dict) -> list[dict]:
    """The documents a request carries (``documents: [{documentType, url, ...}]``).

    Same shape the signup payload uses, so an applicant who is asked for a new
    or replacement document sends it the same way.
    """
    return [
        d
        for d in (data.get("documents") or [])
        if isinstance(d, dict) and (d.get("url") or d.get("documentUrl"))
    ]


async def ensure_application_complete(db: Prisma, user_id: str, data: dict) -> None:
    """Refuse to submit an application that lacks what an admin needs (400).

    Judged on what the application would hold after this request: the phone,
    city and documents already stored, with the ones in ``data`` laid over
    them. Nothing is written here.
    """
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if not therapist:
        # update_therapist_application reports this case itself.
        return
    user = await db.user.find_unique(where={"id": user_id})
    personal = data.get("personal") or {}
    phone = personal.get("phone")
    # The same check the save runs, so a bad number reads the same either way.
    phone = (validate_phone_input(str(phone)) or "").strip() if phone else ""
    verifications = await db.verification.find_many(where={"therapistId": therapist.id})
    missing = missing_requirements(
        phone=phone or getattr(user, "phone", None),
        city=personal.get("city") or therapist.city or getattr(user, "city", None),
        document_types=counted_document_types(
            [*verifications, *_submitted_documents(data)]
        ),
    )
    if missing:
        raise incomplete_error(missing)


async def get_application_sections(db: Prisma, user_id: str) -> dict:
    """Get the therapist's current application data for resume/edit."""
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    user = await db.user.find_unique(where={"id": user_id})

    if not therapist:
        return {
            "personal": {
                "name": user.name if user else "",
                "phone": user.phone or "",
                "city": user.city or "",
                "gender": "",
            },
            "professional": {
                "specialty": "",
                "experience": 0,
                "fee": 0,
                "license": "",
                "bio": "",
            },
            "documents": [],
        }

    verifications = await db.verification.find_many(
        where={"therapistId": therapist.id},
    )

    return {
        "personal": {
            "name": therapist.name,
            "phone": user.phone if user else "",
            "city": therapist.city,
            "gender": therapist.gender,
        },
        "professional": {
            "specialty": therapist.specialty,
            "experience": therapist.experience,
            "fee": therapist.price,
            "license": therapist.licenseNumber or "",
            "bio": therapist.bio,
        },
        "documents": [
            {
                "id": v.id,
                "documentType": v.documentType,
                "documentUrl": v.documentUrl,
                "fileName": v.fileName,
                "status": v.status,
            }
            for v in verifications
        ],
    }


async def update_therapist_application(db: Prisma, user_id: str, data: dict) -> dict:
    """Update therapist application data (for CHANGES_REQUIRED resume)."""
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if not therapist:
        return {"success": False, "error": "No application found"}

    # Update therapist profile fields
    update_data = {}
    personal = data.get("personal", {})
    professional = data.get("professional", {})
    # Checked before anything is written.
    phone = personal.get("phone")
    phone = (validate_phone_input(str(phone)) or "").strip() if phone else ""

    if personal.get("name"):
        update_data["name"] = personal["name"]
    if personal.get("city"):
        update_data["city"] = personal["city"]
    if personal.get("gender"):
        update_data["gender"] = personal["gender"]
    if professional.get("specialty"):
        update_data["specialty"] = professional["specialty"]
    if professional.get("experience") is not None:
        update_data["experience"] = professional["experience"]
    if professional.get("fee") is not None:
        update_data["price"] = professional["fee"]
    if professional.get("license"):
        update_data["licenseNumber"] = professional["license"]
    if professional.get("bio"):
        update_data["bio"] = professional["bio"]

    if update_data:
        await db.therapist.update(where={"id": therapist.id}, data=update_data)

    if phone:
        await set_user_phone(db, user_id, phone)

    for doc in _submitted_documents(data):
        await db.verification.create(
            data={
                "therapistId": therapist.id,
                "documentType": doc.get("documentType") or "Other document",
                "documentUrl": doc.get("url") or doc.get("documentUrl"),
                "fileName": doc.get("fileName"),
                "fileSize": doc.get("fileSize"),
                "status": "Pending review",
                "reportedBy": "Application",
                "phone": phone or None,
            }
        )

    # Reset application status to SUBMITTED
    await db.therapist.update(
        where={"id": therapist.id},
        data={"applicationStatus": "SUBMITTED"},
    )

    return {"success": True}
