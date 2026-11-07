"""Phone identity: Nepali mobile numbers only.

A number is stored twice on `User`: `phone` in the 10-digit national form shown to
people (`9841234567`) and `phoneE164` (`+9779841234567`), the key SMS and the
unique-on-verified index use.
"""

import re
from typing import NamedTuple

import phonenumbers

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
