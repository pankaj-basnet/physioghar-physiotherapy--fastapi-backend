from pydantic import BaseModel, field_validator

from app.services.phone import validate_phone_input


class OnboardingStatusResponse(BaseModel):
    completed: bool
    step: str | None = None

    class Config:
        from_attributes = True


class OnboardingCompleteRequest(BaseModel):
    name: str | None = None
    phone: str | None = None
    city: str | None = None
    address: str | None = None
    dob: str | None = None
    gender: str | None = None
    condition: str | None = None
    medicalHistory: str | None = None
    emergencyName: str | None = None
    emergencyRelation: str | None = None
    emergencyPhone: str | None = None
    password: str | None = None

    _check_phone = field_validator("phone")(validate_phone_input)


class ApplicationSectionFeedback(BaseModel):
    section: str
    message: str


class ApplicationDocumentStatus(BaseModel):
    id: str
    documentType: str
    documentUrl: str | None = None
    fileName: str | None = None
    fileSize: int | None = None
    status: str
    note: str | None = None
    uploadedAt: str | None = None


class ApplicationStatusResponse(BaseModel):
    status: str
    feedback: list[ApplicationSectionFeedback] = []
    verificationStatus: str = "PENDING"
    documents: list[ApplicationDocumentStatus] = []
    note: str | None = None
    isComplete: bool = False
    missing: list[str] = []
    missingMessages: list[str] = []

    class Config:
        from_attributes = True
