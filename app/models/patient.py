from pydantic import BaseModel, computed_field, field_validator, Field

from app.media import thumb_url
from datetime import date


CITIES = ["Kathmandu", "Lalitpur", "Bhaktapur", "Pokhara", "Chitwan", "Biratnagar"]
GENDER_OPTIONS = ["Any", "Male", "Female"]


class FamilyMemberResponse(BaseModel):
    id: str
    name: str = Field(min_length=1, max_length=30)
    relationship: str
    dob: str | None = None
    phone: str | None = None
    gender: str | None = None
    condition: str | None = None

    class Config:
        from_attributes = True


class FamilyMemberCreate(BaseModel):
    name: str = Field(min_length=1, max_length=30)
    relationship: str
    dob: str | None = None
    phone: str | None = None
    gender: str | None = None
    condition: str | None = None

  ## Phone number validation
    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.isdigit():
            raise ValueError('Phone must contain digits only')
        if len(v) != 10:
            raise ValueError('Phone must be 10 digits')
        return v

    ## name vaidation
    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("Name is required")

        v = v.strip()
        if not v:
            raise ValueError("Name cannot be empty")

        if len(v) > 30:
            raise ValueError("Name must be 30 characters or less")

        if not all(part.isalpha() for part in v.split()):
            raise ValueError("Name must contain letters only, without numbers or special characters")

        return v
    
class FamilyMemberUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=30)
    relationship: str | None = None
    dob: str | None = None
    phone: str | None = None
    gender: str | None = None
    condition: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("Name is required")

        v = v.strip()
        if not v:
            raise ValueError("Name cannot be empty")

        if len(v) > 30:
            raise ValueError("Name must be 30 characters or less")

        if not all(part.isalpha() for part in v.split()):
            raise ValueError("Name must contain letters only, without numbers or special characters")

        return v

class PatientProfileResponse(BaseModel):
    id: str
    userId: str
    name: str
    phone: str
    city: str
    photo: str | None = None
    address: str | None = None
    history: str | None = None
    dob: str | None = None
    age: int | None = None
    gender: str = "Any"
    condition: str | None = None
    emergencyName: str | None = None
    emergencyRelation: str | None = None
    emergencyPhone: str | None = None
    notifEmail: bool = True
    notifSms: bool = False
    createdAt: str
    updatedAt: str

    @computed_field
    @property
    def photoThumb(self) -> str | None:
        """A 256px square of the photo, for avatars."""
        return thumb_url(self.photo)

    class Config:
        from_attributes = True


class PatientProfileUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=30)
    city: str | None = None
    address: str | None = None
    history: str | None = None
    condition: str | None = None
    emergencyName: str | None = None
    emergencyRelation: str | None = None
    emergencyPhone: str | None = None
    notifEmail: bool | None = None
    notifSms: bool | None = None
    # Deliberately NOT editable by the patient themselves, so a client cannot
    # write them even by hand: phone, email, date of birth and gender are set
    # at signup/onboarding and only an admin may change them (AdminPatientUpdate).

    @field_validator("emergencyPhone")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        if v is None:
            return v
        digits = "".join(c for c in v if c.isdigit())
        if len(digits) < 7 or len(digits) > 15:
            raise ValueError("Phone number must have 7-15 digits")
        return v

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("Name is required")

        v = v.strip()

        if not v:
            raise ValueError("Name cannot be empty")

        if len(v) > 30:
            raise ValueError("Name must be 30 characters or less")

        if not all(part.isalpha() for part in v.split()):
            raise ValueError("Name must contain letters only, without numbers or special characters")

        return v
    

    @field_validator("city")
    @classmethod
    def validate_city(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if v not in CITIES:
            raise ValueError(f"City must be one of: {', '.join(CITIES)}")
        return v


class NextSessionInfo(BaseModel):
    id: str
    therapistName: str
    therapistId: str
    date: str
    time: str
    type: str
    status: str
    # The therapist's public photo, for the card. Null when they have none.
    therapistPhoto: str | None = None
    therapistPhotoThumb: str | None = None


class PatientDashboardResponse(BaseModel):
    name: str
    totalSessions: int
    completedSessions: int
    upcomingSessions: int
    nextSession: NextSessionInfo | None = None
    referralCode: str
    referralLink: str

    class Config:
        from_attributes = True


class ReferralResponse(BaseModel):
    code: str
    link: str
