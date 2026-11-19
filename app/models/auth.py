import re
import unicodedata

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, computed_field, field_validator

from app.clock import nepal_today
from app.services.phone import validate_phone_input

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


# What the apps offer wherever gender is collected (mobile: Female, Male, Other,
# Prefer not to say; web: Male, Female, Other). "Any" is the PatientProfile
# column default, so a profile that never set one can be saved back unchanged.
# Signup itself stores free text; the profile editors are the strict ones.
GENDER_VALUES = ("Male", "Female", "Other", "Prefer not to say", "Any")
DOB_EARLIEST = date(1900, 1, 1)
_DOB_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_gender_value(value: str | None) -> str | None:
    """Canonical spelling of an accepted gender, or ValueError."""
    if value is None:
        return None
    wanted = " ".join(value.split()).casefold()
    for allowed in GENDER_VALUES:
        if allowed.casefold() == wanted:
            return allowed
    raise ValueError("Gender must be one of: " + ", ".join(GENDER_VALUES))


def validate_dob_value(value: str | None) -> str | None:
    """A date of birth as ``YYYY-MM-DD``: a real date, not in the future (Nepal
    calendar day) and not before 1900-01-01. A blank value means "not given"."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if not _DOB_PATTERN.match(text):
        raise ValueError("Date of birth must be in YYYY-MM-DD format")
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        raise ValueError("Date of birth is not a valid date")
    if parsed > nepal_today():
        raise ValueError("Date of birth cannot be in the future")
    if parsed < DOB_EARLIEST:
        raise ValueError("Date of birth cannot be before 1900-01-01")
    return text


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
    address: str | None = None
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

    # The one phone rule (app/services/phone.py): it decides what is a valid Nepal
    # mobile and what is stored. Signup must not carry a second rule that could
    # disagree with it.
    _check_phone = field_validator("phone")(validate_phone_input)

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
    # Read from the row, never serialised; clients get `phoneVerified`.
    phoneVerifiedAt: datetime | None = Field(default=None, exclude=True)

    @computed_field
    @property
    def phoneVerified(self) -> bool:
        return self.phoneVerifiedAt is not None

    class Config:
        from_attributes = True


class UserUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=30)
    city: str | None = None
    phone: str | None = None
    specialty: str | None = None

    _check_phone = field_validator("phone")(validate_phone_input)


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


class EmailChangeRequest(BaseModel):
    newEmail: EmailStr

    @field_validator("newEmail", mode="before")
    @classmethod
    def _tidy_email(cls, value):
        return value.strip().lower() if isinstance(value, str) else value


class EmailChangeConfirmRequest(EmailChangeRequest):
    code: str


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
