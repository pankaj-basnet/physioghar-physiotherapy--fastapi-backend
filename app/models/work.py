"""Request and response shapes for "Where I work" (SCRUM-149)."""

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from app.media import thumb_url

from app.models.visit_location import in_nepal
from app.services.phone import validate_clinic_phone

WorkModeValue = Literal["HOME_VISIT", "CLINIC", "BOTH"]


class WorkModeUpdate(BaseModel):
    workMode: WorkModeValue


class ClinicWrite(BaseModel):
    """Create or edit a clinic the therapist owns.

    On an edit a field left out (None) keeps its value; on create `facilities`
    and `isActive` fall back to "none" and "paused" (a clinic needs photos
    before it can be switched on, and photos come after the clinic exists).
    """

    name: str = Field(min_length=1, max_length=120)
    address: str = Field(min_length=1, max_length=200)
    latitude: float
    longitude: float
    phone: str
    area: str | None = Field(default=None, max_length=80)
    city: str | None = Field(default=None, max_length=80)
    facilities: list[str] | None = None
    isActive: bool | None = None

    @field_validator("name", "address", "area", "city", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("name", "address")
    @classmethod
    def _not_blank(cls, value):
        if not value:
            raise ValueError("This field is required")
        return value

    @field_validator("phone")
    @classmethod
    def _phone(cls, value):
        return validate_clinic_phone(value)

    @model_validator(mode="after")
    def _pin_in_nepal(self):
        if not in_nepal(self.latitude, self.longitude):
            raise ValueError("The clinic location must be in Nepal")
        return self


class ClinicPhotoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    url: str
    caption: str

    @computed_field
    @property
    def thumbUrl(self) -> str | None:
        return thumb_url(self.url)


class OwnClinicResponse(BaseModel):
    id: str
    name: str
    address: str
    area: str
    city: str
    phone: str
    latitude: float | None = None
    longitude: float | None = None
    facilities: list[str]
    isActive: bool
    reviewStatus: Literal["PENDING", "APPROVED", "REJECTED"]
    reviewNote: str | None = None
    photoCount: int
    photos: list[ClinicPhotoOut]
    createdAt: datetime


class OwnClinicListResponse(BaseModel):
    clinics: list[OwnClinicResponse]


class WorkResponse(BaseModel):
    workMode: WorkModeValue
    # Whether the therapist has a home-visit base point. The service-area
    # screens own the point itself; the hub only needs to know it is set.
    serviceAreaSet: bool
    clinics: list[OwnClinicResponse]


class ClinicReject(BaseModel):
    note: str | None = Field(default=None, max_length=300)
