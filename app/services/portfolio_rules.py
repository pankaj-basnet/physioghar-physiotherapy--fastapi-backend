"""What a therapist may say about themselves, and in what shape (SCRUM-150).

Pure rules, no database: the fixed specialty and language lists, the document
slots, the limits, the contact-detail filter and the file rules. The services
and routers raise the errors built here, so every failure has a stable `code`
the apps translate, next to an English `message`.
"""

import re
from pathlib import Path

from fastapi import HTTPException

from app.services.therapist_requirements import CERTIFICATION_TYPES

BIO_MAX = 500
HEADLINE_MAX = 80
EXPERIENCE_MAX = 60
SPECIALTIES_MAX = 5
WORK_PHOTOS_MAX = 6
CERTIFICATIONS_MAX = 20
CERT_TEXT_MAX = 120
CERT_YEAR_MIN = 1950
FILE_MAX_BYTES = 5 * 1024 * 1024
FILE_MAX_MB = FILE_MAX_BYTES // (1024 * 1024)
DOCUMENT_REVIEW_HOURS = 48
SUPERSEDED_RETENTION_DAYS = 30

# The specialties a therapist can pick: (English label, Nepali label). The
# stored value is the English label, because ``Therapist.specialty`` (the first
# one) is matched as text by packages and the listing filter. A therapist whose
# stored specialty is not in this list (older, free text) keeps it until they
# remove it.
SPECIALTIES: tuple[tuple[str, str], ...] = (
    ("Sports & post-surgery", "खेलकुद र शल्यक्रिया पछिको"),
    ("Neuro", "स्नायु (न्युरो)"),
    ("Pediatric", "बाल रोग"),
    ("Orthopaedic", "हाडजोर्नी (अर्थोपेडिक)"),
    ("Elderly care", "ज्येष्ठ नागरिक हेरचाह"),
)

# (code, English label, Nepali label)
LANGUAGES: tuple[tuple[str, str, str], ...] = (
    ("ne", "Nepali", "नेपाली"),
    ("en", "English", "अंग्रेजी"),
    ("hi", "Hindi", "हिन्दी"),
)
LANGUAGE_CODES = frozenset(code for code, _, _ in LANGUAGES)

NMC_LICENSE = "NMC_LICENSE"
CITIZENSHIP_ID = "CITIZENSHIP_ID"
EDUCATION_CERT = "EDUCATION_CERT"
EXPERIENCE_CERT = "EXPERIENCE_CERT"

# slot -> (``Verification.documentType`` written for it, required). The type
# strings are read back by ``therapist_requirements.document_kind``: the licence
# and the educational certificate count towards the signup requirements.
DOCUMENT_SLOTS: dict[str, tuple[str, bool]] = {
    NMC_LICENSE: ("NMC license", True),
    CITIZENSHIP_ID: ("Citizenship / ID", True),
    EDUCATION_CERT: ("Educational Certificate", True),
    EXPERIENCE_CERT: ("Experience Certificate", False),
}

DOCUMENT_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".pdf"})
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})


def fail(status_code: int, code: str, message: str, field: str | None = None) -> HTTPException:
    """An error with a machine ``code`` (and the ``field`` it is about)."""
    detail = {"message": message, "code": code}
    if field:
        detail["field"] = field
    return HTTPException(status_code=status_code, detail=detail)


def slot_for_type(document_type: str | None) -> str | None:
    """The slot a stored ``documentType`` belongs to, for rows written before
    slots existed. The migration's backfill reads it the same way."""
    text = " ".join((document_type or "").lower().split())
    if not text:
        return None
    if text in CERTIFICATION_TYPES:
        return EDUCATION_CERT
    if "experience" in text:
        return EXPERIENCE_CERT
    if any(word in text for word in ("citizen", "id proof", "government id", "national id")):
        return CITIZENSHIP_ID
    if "nmc" in text or "licen" in text:
        return NMC_LICENSE
    return None


def document_slot(row) -> str | None:
    return getattr(row, "slot", None) or slot_for_type(getattr(row, "documentType", None))


# ── Contact details ────────────────────────────────────────────────────────

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|np|info|io|co|me|app|biz|edu|gov)\b",
    re.IGNORECASE,
)
_DIGIT_RUN = re.compile(r"\+?\d(?:[\s.()-]?\d){7,}")
_YEARS_ONLY = re.compile(r"(?:(?:19|20)\d{2})+")


def has_contact_details(text: str) -> bool:
    """Whether the text carries a phone number, an email address or a web link.

    Patients are reached through the app; a number in a bio is how a visit
    leaves the platform. A run of years ("2015-2020") is not a phone number.
    """
    if _EMAIL.search(text) or _URL.search(text):
        return True
    for run in _DIGIT_RUN.finditer(text):
        if not _YEARS_ONLY.fullmatch(re.sub(r"\D", "", run.group())):
            return True
    return False


def check_no_contact_details(text: str, field: str) -> None:
    if has_contact_details(text):
        raise fail(
            422,
            "CONTACT_DETAILS",
            "Remove phone numbers, email addresses and web links. "
            "Patients contact you through PhysioGhar.",
            field,
        )


# ── The profile fields ─────────────────────────────────────────────────────


def effective_specialties(specialties, specialty: str | None) -> list[str]:
    """The therapist's specialties as shown: the stored list while its first
    entry is still the ``specialty`` column, else just that column.

    Signup, the onboarding application and the admin edit write ``specialty``
    alone, so the list can lag behind it.
    """
    listed = [s for s in (specialties or []) if s]
    if listed and listed[0] == specialty:
        return listed
    return [specialty] if specialty else []


def apply_profile_content_rules(data: dict, existing) -> dict:
    """Validate the bio, headline, specialties and languages of a profile write.

    Returns the data to store: ``specialty`` is the first of ``specialties``
    (and a legacy client that sends only a *different* ``specialty`` gets
    ``specialties`` to match), the headline and bio are trimmed. Raises a 422 ``HTTPException``
    for the first rule that fails.

    The bio rules apply only when the bio changes: a therapist whose older bio
    is longer than the limit can still save everything else.
    """
    data = dict(data)

    if (headline := data.get("headline")) is not None:
        headline = headline.strip()
        if len(headline) > HEADLINE_MAX:
            raise fail(
                422, "HEADLINE_TOO_LONG", f"Keep the headline to {HEADLINE_MAX} characters.", "headline"
            )
        check_no_contact_details(headline, "headline")
        data["headline"] = headline

    if (bio := data.get("bio")) is not None:
        bio = bio.strip()
        data["bio"] = bio
        if bio != (getattr(existing, "bio", None) or "").strip():
            if len(bio) > BIO_MAX:
                raise fail(422, "BIO_TOO_LONG", f"Keep your bio to {BIO_MAX} characters.", "bio")
            check_no_contact_details(bio, "bio")

    if "specialties" in data:
        data["specialties"] = _checked_specialties(data["specialties"], existing)
        data["specialty"] = data["specialties"][0]
    elif data.get("specialty"):
        specialty = data["specialty"].strip()
        if specialty == getattr(existing, "specialty", None):
            # A form that always sends the single specialty back (the edit
            # screen, the web) must not collapse the therapist's list to it.
            del data["specialty"]
        else:
            data["specialty"] = specialty
            data["specialties"] = [specialty]

    if "languages" in data:
        data["languages"] = _checked_languages(data["languages"])
    return data


def _checked_specialties(values: list[str], existing) -> list[str]:
    chosen: list[str] = []
    for value in values:
        value = value.strip()
        if value and value not in chosen:
            chosen.append(value)
    if not chosen:
        raise fail(422, "SPECIALTY_REQUIRED", "Add at least one specialization.", "specialties")
    if len(chosen) > SPECIALTIES_MAX:
        raise fail(
            422,
            "TOO_MANY_SPECIALTIES",
            f"Choose up to {SPECIALTIES_MAX} specializations.",
            "specialties",
        )
    allowed = {label for label, _ in SPECIALTIES}
    allowed.update(
        effective_specialties(
            getattr(existing, "specialties", None), getattr(existing, "specialty", None)
        )
    )
    if any(value not in allowed for value in chosen):
        raise fail(422, "SPECIALTY_UNKNOWN", "Choose specializations from the list.", "specialties")
    return chosen


def _checked_languages(values: list[str]) -> list[str]:
    chosen: list[str] = []
    for value in values:
        value = value.strip().lower()
        if value not in chosen:
            chosen.append(value)
    if not chosen:
        raise fail(422, "LANGUAGE_REQUIRED", "Choose at least one language.", "languages")
    if any(value not in LANGUAGE_CODES for value in chosen):
        raise fail(422, "LANGUAGE_UNKNOWN", "Choose languages from the list.", "languages")
    return chosen


# ── Files ──────────────────────────────────────────────────────────────────


def check_file_name_and_size(
    filename: str, size: int, allowed: frozenset[str] = DOCUMENT_EXTENSIONS
) -> str:
    """The lower-case extension of an acceptable upload, else 400 / 413."""
    ext = Path(filename).suffix.lower()
    if ext not in allowed:
        names = sorted({e.lstrip(".").upper().replace("JPEG", "JPG") for e in allowed})
        raise fail(400, "FILE_TYPE", f"Upload a {', '.join(names[:-1])} or {names[-1]} file.", "file")
    if size > FILE_MAX_BYTES:
        raise fail(413, "FILE_TOO_LARGE", f"The file must be {FILE_MAX_MB} MB or smaller", "file")
    return ext
