"""Phone identity: Nepali mobile numbers only.

A number is stored twice on `User`: `phone` in the 10-digit national form shown to
people (`9841234567`) and `phoneE164` (`+9779841234567`), the key SMS and the
unique-on-verified index use.
"""

import re
from typing import NamedTuple

import phonenumbers
from fastapi import HTTPException

from prisma import Prisma

COUNTRY_CODE = 977
INVALID_PHONE_MESSAGE = "Enter a valid Nepali mobile number"

_ALLOWED = re.compile(r"\+?[0-9]+")
_SEPARATORS = re.compile(r"[\s\-().]")
_MOBILE = re.compile(r"9[678][0-9]{8}")


class Normalized(NamedTuple):
    national: str
    e164: str


def normalize_nepal_mobile(raw: str | None) -> Normalized | None:
    """Return the national and E.164 forms of a Nepali mobile, or None if `raw`
    is empty or is not one (landlines, other countries, wrong length)."""
    if not raw:
        return None
    cleaned = _SEPARATORS.sub("", raw)
    if not _ALLOWED.fullmatch(cleaned):
        return None
    try:
        parsed = phonenumbers.parse(cleaned, "NP")
    except phonenumbers.NumberParseException:
        return None
    if parsed.country_code != COUNTRY_CODE:
        return None
    national = str(parsed.national_number)
    if not _MOBILE.fullmatch(national):
        return None
    return Normalized(national, f"+{COUNTRY_CODE}{national}")


def national_from_e164(e164: str) -> str:
    return e164.removeprefix(f"+{COUNTRY_CODE}")


def mask_phone(value: str) -> str:
    """`98****1234` from a national or E.164 number, for logs and admin lists."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) < 10:
        return "****"
    national = digits[-10:]
    return f"{national[:2]}****{national[-4:]}"


class InvalidPhoneError(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=422, detail=INVALID_PHONE_MESSAGE)


def validate_phone_input(raw: str | None) -> str | None:
    """Request-model check: the national form of a valid number, an empty value
    unchanged (each model decides whether empty is allowed), else a 422."""
    if raw is None or not raw.strip():
        return raw
    normalized = normalize_nepal_mobile(raw)
    if normalized is None:
        raise InvalidPhoneError()
    return normalized.national


def phone_columns(raw: str | None, *, allow_clear: bool = False) -> dict:
    """`User.phone` and `User.phoneE164` values for `raw`. Empty input clears
    both when `allow_clear`, otherwise it is invalid like any other bad number."""
    if raw is None or not raw.strip():
        if not allow_clear:
            raise InvalidPhoneError()
        return {"phone": None, "phoneE164": None}
    normalized = normalize_nepal_mobile(raw)
    if normalized is None:
        raise InvalidPhoneError()
    return {"phone": normalized.national, "phoneE164": normalized.e164}


async def set_user_phone(db: Prisma, user_id: str, raw: str | None, *, allow_clear: bool = False):
    """The only way an existing user's phone changes. Stores the normalised
    number, drops the verification when the number itself changed, and mirrors
    the number to the patient profile. Returns the user row."""
    columns = phone_columns(raw, allow_clear=allow_clear)
    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.phoneE164 != columns["phoneE164"]:
        columns["phoneVerifiedAt"] = None
    if any(getattr(user, key) != value for key, value in columns.items()):
        user = await db.user.update(where={"id": user_id}, data=columns)
    await db.patientprofile.update_many(
        where={"userId": user_id}, data={"phone": columns["phone"] or ""}
    )
    return user


INVALID_CLINIC_PHONE_MESSAGE = "Enter a valid mobile or landline number"

_LANDLINE = re.compile(r"01[0-9]{7}|0[2-9][0-9]{7}")


def normalize_clinic_phone(raw: str | None) -> str | None:
    """A clinic's contact number: a Nepali mobile (`9841234567`) or a landline
    (`01-4412345` in the valley, `061-520000` elsewhere), or None if `raw` is
    neither. A clinic phone is shown to patients, not verified or used to log in."""
    if not raw:
        return None
    mobile = normalize_nepal_mobile(raw)
    if mobile is not None:
        return mobile.national
    cleaned = _SEPARATORS.sub("", raw)
    if not _ALLOWED.fullmatch(cleaned):
        return None
    international = False
    for prefix in (f"+{COUNTRY_CODE}", f"00{COUNTRY_CODE}"):
        if cleaned.startswith(prefix):
            cleaned, international = cleaned[len(prefix):], True
            break
    if "+" in cleaned:
        return None
    if international and not cleaned.startswith("0"):
        cleaned = "0" + cleaned
    if not _LANDLINE.fullmatch(cleaned):
        return None
    area = 2 if cleaned.startswith("01") else 3
    return f"{cleaned[:area]}-{cleaned[area:]}"


def validate_clinic_phone(raw: str | None) -> str:
    """The normalised clinic phone, else a 422."""
    normalized = normalize_clinic_phone(raw)
    if normalized is None:
        raise HTTPException(status_code=422, detail=INVALID_CLINIC_PHONE_MESSAGE)
    return normalized
