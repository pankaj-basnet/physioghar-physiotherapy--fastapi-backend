import re
import unicodedata

from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

PASSWORD_MIN_LENGTH = 8
_PASSWORD_COMPLEXITY = (
    (re.compile(r"[A-Z]"), "an uppercase letter"),
    (re.compile(r"[a-z]"), "a lowercase letter"),
    (re.compile(r"[0-9]"), "a number"),
    (re.compile(r"[^A-Za-z0-9]"), "a special character"),
)


def validate_password_strength(value: str) -> str:
    """Enforce the same policy the UI advertises, server-side, so the API
    cannot be called directly to set a weak password."""
    if len(value) < PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long"
        )
    missing = [label for pattern, label in _PASSWORD_COMPLEXITY if not pattern.search(value)]
    if missing:
        raise ValueError("Password must contain " + ", ".join(missing))
    return value


PERSON_NAME_MIN_LENGTH = 2
PERSON_NAME_MAX_LENGTH = 30
# Typographic apostrophe: phone keyboards substitute it for the plain one.
_PERSON_NAME_PUNCTUATION = frozenset("'\u2019-.")


def validate_person_name(value: str | None) -> str:
    """Shared rule for a person's name (signup, profiles, family members).

    Whitespace is trimmed and collapsed, then the name must be 2-30 characters
    made of letters of any script, combining marks (Devanagari vowel signs are
    marks, not letters), spaces and ' - . only. Returns the normalised name.
    """
    if value is None:
        raise ValueError("Name is required")
    name = " ".join(value.split())
    if not name:
        raise ValueError("Name cannot be empty")
    if len(name) < PERSON_NAME_MIN_LENGTH:
        raise ValueError(f"Name must be at least {PERSON_NAME_MIN_LENGTH} characters long")
    if len(name) > PERSON_NAME_MAX_LENGTH:
        raise ValueError(f"Name must be {PERSON_NAME_MAX_LENGTH} characters or less")
    allowed = all(
        ch == " "
        or ch in _PERSON_NAME_PUNCTUATION
        or unicodedata.category(ch)[0] in ("L", "M")
        for ch in name
    )
    if not allowed or not any(unicodedata.category(ch)[0] == "L" for ch in name):
        raise ValueError(
            "Name can contain only letters, spaces, apostrophes, hyphens and dots"
        )
    return name


_NEPAL_MOBILE = re.compile(r"9[678]\d{8}")


def validate_nepal_mobile(value: str | None) -> str | None:
    """A Nepal mobile number: 10 digits starting 96, 97 or 98, optionally
    written with spaces/dashes and a +977 / 977 prefix. Empty means "not
    given" and passes through. The accepted string is returned unchanged
    (only trimmed), so what is stored stays in whatever format the client sent.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return value
    compact = re.sub(r"[\s-]", "", text)
    for prefix in ("+977", "977"):
        if compact.startswith(prefix):
            compact = compact[len(prefix):]
            break
    if not _NEPAL_MOBILE.fullmatch(compact):
        raise ValueError(
            "Phone must be a 10-digit Nepal mobile number starting with 96, 97 or 98"
        )
    return text


class VerificationDoc(BaseModel):
    documentType: str = Field(..., max_length=64)
    url: str
    fileName: str | None = None
    fileSize: int | None = None


class SignupRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=PERSON_NAME_MAX_LENGTH)
    email: EmailStr
    password: str | None = None
    role: Literal["PATIENT", "THERAPIST"] = "PATIENT"
    city: str | None = None
    phone: str | None = None
    dob: str | None = None
    specialty: str | None = None
    # Code the new user typed, or that arrived on a referral link.
    referralCode: str | None = Field(default=None, max_length=32)
    gender: str | None = None
    license: str | None = None
    experience: int | None = None
    fee: float | None = None
    bio: str | None = None
    documents: list[VerificationDoc] | None = None

    @field_validator("password")
    @classmethod
    def _check_signup_password(cls, value: str | None) -> str | None:
        # Therapists may sign up without a password (a temp one is issued on
        # approval), so an empty/None value is allowed here.
        if value is None or value == "":
            return value
        return validate_password_strength(value)


    @field_validator("name")
    @classmethod
    def _check_signup_name(cls, v: str | None) -> str:
        return validate_person_name(v)

    @field_validator("phone")
    @classmethod
    def _check_signup_phone(cls, v: str | None) -> str | None:
        return validate_nepal_mobile(v)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str | None = None
    token_type: str = "bearer"
    user: "UserResponse"


class UserResponse(BaseModel):
    id: str
    name: str
    email: str
    role: str
    city: str | None = None
    phone: str | None = None
    specialty: str | None = None
    status: str
    photo: str | None = None
    mustChangePassword: bool = False
    # False for Google-created accounts that have not set a password yet; the
    # UI then offers "set password" without asking for a current one.
    hasPassword: bool = True

    class Config:
        from_attributes = True


class UserUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=30)
    city: str | None = None
    phone: str | None = None
    specialty: str | None = None


class ChangePasswordRequest(BaseModel):
    # Required unless the account has no user-chosen password yet (hasPassword).
    current_password: str | None = None
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _check_new_password(cls, value: str) -> str:
        return validate_password_strength(value)


class DeleteAccountRequest(BaseModel):
    password: str | None = None


class SendOtpRequest(BaseModel):
    email: EmailStr
    # Capped like the signup name so a bad name fails at the first step.
    name: str = Field(default="", max_length=PERSON_NAME_MAX_LENGTH)


class VerifyOtpRequest(BaseModel):
    email: EmailStr
    code: str
    purpose: str = "signup"


class ForgotPasswordRequest(BaseModel):
    email: EmailStr
    name: str = ""


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    code: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _check_reset_password(cls, value: str) -> str:
        return validate_password_strength(value)
