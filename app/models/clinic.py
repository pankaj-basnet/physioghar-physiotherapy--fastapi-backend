from datetime import datetime

from pydantic import BaseModel, Field

from app.models.work import ClinicPhotoOut


class ClinicCreate(BaseModel):
    name: str
    area: str
    city: str
    address: str
    services: list[str]
    phone: str
    hours: str
    therapistIds: list[str] = Field(default_factory=list)


class ClinicUpdate(BaseModel):
    name: str | None = None
    area: str | None = None
    city: str | None = None
    address: str | None = None
    services: list[str] | None = None
    phone: str | None = None
    hours: str | None = None
    therapistIds: list[str] = Field(default_factory=list)


class ClinicResponse(BaseModel):
    id: str
    name: str
    area: str
    city: str
    address: str
    services: list[str]
    phone: str
    hours: str
    therapistIds: list[str] = Field(default_factory=list)
    createdAt: datetime
    updatedAt: datetime
    latitude: float | None = None
    longitude: float | None = None
    facilities: list[str] = Field(default_factory=list)
    isActive: bool = True
    photos: list[ClinicPhotoOut] = Field(default_factory=list)

    class Config:
        from_attributes = True


class ClinicListResponse(BaseModel):
    clinics: list[ClinicResponse]
    total: int
