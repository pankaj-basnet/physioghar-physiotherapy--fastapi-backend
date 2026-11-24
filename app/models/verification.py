from datetime import datetime
from pydantic import BaseModel, Field


class VerificationCreate(BaseModel):
    therapistId: str
    documentType: str = Field(..., max_length=64)
    documentUrl: str | None = None
    fileName: str | None = None
    fileSize: int | None = None
    expires: str | None = None
    note: str | None = Field(default=None, max_length=2000)
    severity: str | None = Field(default=None, max_length=16)
    reportedBy: str | None = None
    phone: str | None = None


class VerificationUpdate(BaseModel):
    documentType: str | None = Field(default=None, max_length=64)
    status: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=2000)
    severity: str | None = Field(default=None, max_length=16)
    expires: str | None = None


class VerificationResponse(BaseModel):
    id: str
    therapistId: str
    therapist: str
    documentType: str
    documentUrl: str | None = None
    fileName: str | None = None
    fileSize: int | None = None
    uploaded: datetime
    expires: datetime | None = None
    status: str
    note: str | None = None
    severity: str | None = None
    reportedBy: str | None = None
    phone: str | None = None
    city: str | None = None
    address: str | None = None
    createdAt: datetime
    updatedAt: datetime
    # Which portfolio slot the document is (NMC_LICENSE, CITIZENSHIP_ID,
    # EDUCATION_CERT, EXPERIENCE_CERT); null for a type that is none of them.
    slot: str | None = None

    class Config:
        from_attributes = True


class VerificationListResponse(BaseModel):
    items: list[VerificationResponse]
    total: int
