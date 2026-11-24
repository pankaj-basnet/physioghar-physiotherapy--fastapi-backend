"""Shapes of the therapist's bio and portfolio (SCRUM-150)."""

from datetime import datetime

from pydantic import BaseModel


class PortfolioLimits(BaseModel):
    bioMax: int
    headlineMax: int
    experienceMax: int
    specialtiesMax: int
    workPhotosMax: int
    certificationsMax: int
    fileMaxBytes: int


class SpecialtyOption(BaseModel):
    key: str
    label: str
    labelNe: str


class LanguageOption(BaseModel):
    code: str
    label: str
    labelNe: str


class DocumentSlotOption(BaseModel):
    slot: str
    required: bool


class PortfolioOptions(BaseModel):
    specialties: list[SpecialtyOption]
    languages: list[LanguageOption]
    documentSlots: list[DocumentSlotOption]
    limits: PortfolioLimits


class PortfolioDocument(BaseModel):
    id: str
    slot: str | None = None
    documentType: str | None = None
    documentUrl: str | None = None
    fileName: str | None = None
    fileSize: int | None = None
    status: str | None = None
    note: str | None = None
    uploadedAt: datetime | None = None


class DocumentSlot(BaseModel):
    """One required (or optional) document of the portfolio.

    ``document`` is the newest file in the slot, whatever its status.
    ``activeDocument`` is the newest *verified* one: while a replacement waits
    for review (or was rejected) that one stays valid.
    """

    slot: str
    required: bool
    document: PortfolioDocument | None = None
    activeDocument: PortfolioDocument | None = None


class DocumentUploadResponse(BaseModel):
    document: PortfolioDocument
    reviewEtaHours: int


class CertificationResponse(BaseModel):
    id: str
    title: str
    issuer: str
    year: int | None = None
    fileUrl: str | None = None
    fileName: str | None = None
    fileSize: int | None = None
    showOnPublicProfile: bool = True
    status: str = "Pending review"
    note: str | None = None


class WorkPhotoResponse(BaseModel):
    id: str
    url: str
    thumbUrl: str | None = None
    position: int = 0


class PublicCertification(BaseModel):
    """What a patient sees of a certification: never the file."""

    id: str
    title: str
    issuer: str
    year: int | None = None
    verified: bool = False


class PublicWorkPhoto(BaseModel):
    id: str
    url: str
    thumbUrl: str | None = None


class CertificationVerdict(BaseModel):
    status: str
    note: str | None = None


class AdminPortfolioResponse(BaseModel):
    certifications: list[CertificationResponse]
    workPhotos: list[WorkPhotoResponse]
