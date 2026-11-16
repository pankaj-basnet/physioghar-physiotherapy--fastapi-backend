from datetime import datetime

from pydantic import AliasChoices, BaseModel, Field, field_validator


class ReportCreate(BaseModel):
    patientId: str = Field(min_length=1, max_length=64)
    therapistId: str | None = Field(default=None, max_length=64)
    sessionId: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=10000)
    fileUrl: str | None = Field(default=None, max_length=4000)


class ReportUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    content: str | None = Field(default=None, max_length=10000)
    fileUrl: str | None = Field(default=None, max_length=4000)


class ReportTherapist(BaseModel):
    """Who filed a report, as the patient reads it on the card viewer."""

    name: str = ""
    # `Therapist.licenseNumber`; null when the therapist has none on file.
    nmcNumber: str | None = Field(
        default=None, validation_alias=AliasChoices("nmcNumber", "licenseNumber")
    )

    @field_validator("nmcNumber")
    @classmethod
    def _blank_is_none(cls, value):
        value = (value or "").strip()
        return value or None

    class Config:
        from_attributes = True


class ReportResponse(BaseModel):
    id: str
    patientId: str
    therapistId: str | None = None
    sessionId: str | None = None
    title: str
    content: str
    fileUrl: str | None = None
    # PROGRESS_CARD, NOTE or FILE (a report filed before progress cards).
    kind: str = "FILE"
    sharedWithPatient: bool = True
    fileName: str | None = None
    fileSize: int | None = None
    # Filled by the list endpoints, which load the relation; null elsewhere.
    therapist: ReportTherapist | None = None
    createdAt: datetime
    updatedAt: datetime

    class Config:
        from_attributes = True
