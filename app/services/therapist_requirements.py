"""What a therapist must give before an admin can verify them (SCRUM-136).

One rule, used by three callers: therapist signup, the onboarding application's
submit step (``PUT /therapists/me/application``) and the completeness flag of
``GET /therapists/me/application-status``. Each of them refuses or reports in
the same words.

The requirements:

* a phone number (``User.phone`` is the source of truth; the number itself is
  validated by ``app.services.phone``, this module only asks that there is one),
* a location: the city. ``Therapist.city`` / ``User.city`` is the only location
  the signup and the application collect today, so that is what is required;
  ``User.address`` stays optional (neither client has an address field for
  therapists),
* both documents: an NMC licence and a certification.

A document that an admin has marked Rejected does not count: the therapist has
to upload a replacement.
"""

from fastapi import HTTPException, status

PHONE = "PHONE"
LOCATION = "LOCATION"
NMC_LICENSE = "NMC_LICENSE"
CERTIFICATION = "CERTIFICATION"

# Order is the order messages are reported in.
ALL_REQUIREMENTS = (PHONE, LOCATION, NMC_LICENSE, CERTIFICATION)

MESSAGES = {
    PHONE: "A phone number is required",
    LOCATION: "A location is required",
    NMC_LICENSE: "An NMC license document is required",
    CERTIFICATION: "A certification document is required",
}

REJECTED_DOCUMENT_STATUS = "Rejected"

# The document types that are the certification: an exact match, because a
# substring match let an "Experience Certificate" stand in for the degree.
CERTIFICATION_TYPES = frozenset(
    {"certification", "certificate", "degree certificate", "educational certificate"}
)


def document_kind(document_type: str | None) -> str | None:
    """Which required document a stored ``documentType`` is, or None.

    The clients send ``NMC license`` and ``Certification``. The certification is
    matched exactly (case and spacing aside, see ``CERTIFICATION_TYPES``); the
    licence loosely (spelling licence/license) so a hand-entered admin type such
    as ``Practice license`` still counts as the licence.
    """
    text = " ".join((document_type or "").lower().split())
    if not text:
        return None
    if text in CERTIFICATION_TYPES:
        return CERTIFICATION
    if "nmc" in text or "licen" in text:
        return NMC_LICENSE
    return None


def missing_requirements(
    *,
    phone: str | None,
    city: str | None,
    document_types: list[str | None],
) -> list[str]:
    """The requirement codes that are not met, in ``ALL_REQUIREMENTS`` order.

    ``document_types`` holds the type of every document that counts (the caller
    drops rejected and url-less ones).
    """
    kinds = {document_kind(t) for t in document_types}
    missing = []
    if not (phone or "").strip():
        missing.append(PHONE)
    if not (city or "").strip():
        missing.append(LOCATION)
    if NMC_LICENSE not in kinds:
        missing.append(NMC_LICENSE)
    if CERTIFICATION not in kinds:
        missing.append(CERTIFICATION)
    return missing


def requirement_messages(missing: list[str]) -> list[str]:
    return [MESSAGES[code] for code in missing]


def incomplete_error(missing: list[str]) -> HTTPException:
    """400 naming everything that is missing, one sentence per item."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="; ".join(requirement_messages(missing)),
    )


def counted_document_types(documents) -> list[str | None]:
    """Types of the documents that count: with a file, and not rejected.

    Accepts signup payload dicts (``url``) and Verification rows
    (``documentUrl``, ``status``).
    """
    counted = []
    for doc in documents or []:
        if isinstance(doc, dict):
            url = doc.get("url") or doc.get("documentUrl")
            doc_status = doc.get("status")
            doc_type = doc.get("documentType")
        else:
            url = getattr(doc, "documentUrl", None)
            doc_status = getattr(doc, "status", None)
            doc_type = getattr(doc, "documentType", None)
        if not (url or "").strip():
            continue
        if doc_status == REJECTED_DOCUMENT_STATUS:
            continue
        counted.append(doc_type)
    return counted


def require_complete_signup(payload: dict) -> None:
    """Refuse a therapist signup that lacks anything an admin needs (400)."""
    missing = missing_requirements(
        phone=payload.get("phone"),
        city=payload.get("city"),
        document_types=counted_document_types(payload.get("documents")),
    )
    if missing:
        raise incomplete_error(missing)
