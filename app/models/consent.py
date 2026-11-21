"""Patient consent form: the admin-edited content and the signed records."""

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

# Generous limits; they only stop a runaway paste from bloating every response.
MAX_SECTIONS = 30
MAX_ITEMS = 20
MAX_TEXT = 8000
MAX_SHORT = 300


class LocalizedText(BaseModel):
    """A piece of copy in both app languages. Nepali falls back to English when blank."""

    en: str = Field(default="", max_length=MAX_TEXT)
    ne: str = Field(default="", max_length=MAX_TEXT)


class ConsentSection(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    heading: LocalizedText = LocalizedText()
    body: LocalizedText = LocalizedText()


class ConsentItem(BaseModel):
    """One checkbox the patient ticks. Required items must all be ticked to sign."""

    id: str = Field(min_length=1, max_length=64)
    text: LocalizedText = LocalizedText()
    required: bool = True


class ConsentContent(BaseModel):
    title: LocalizedText = LocalizedText()
    intro: LocalizedText = LocalizedText()
    sections: list[ConsentSection] = Field(default_factory=list, max_length=MAX_SECTIONS)
    items: list[ConsentItem] = Field(default_factory=list, max_length=MAX_ITEMS)


class ConsentVersionResponse(BaseModel):
    version: int
    content: ConsentContent
    publishedAt: datetime


class ConsentSubjectStatus(BaseModel):
    """Whether one person (the account holder or a family member) has accepted the current version."""

    familyMemberId: str | None = None
    name: str
    accepted: bool
    acceptedVersion: int | None = None
    acceptedAt: datetime | None = None


class MyConsentStatusResponse(BaseModel):
    # True when a form is published and the account holder hasn't accepted its current version.
    required: bool
    current: ConsentVersionResponse | None = None
    holder: ConsentSubjectStatus | None = None
    familyMembers: list[ConsentSubjectStatus] = Field(default_factory=list)


class ConsentAcceptRequest(BaseModel):
    # The version the patient read; refused if admin published a newer one meanwhile.
    version: int
    signedName: str = Field(min_length=2, max_length=MAX_SHORT)
    acceptedItems: list[str] = Field(default_factory=list, max_length=MAX_ITEMS)
    locale: str = Field(default="en", max_length=8)
    familyMemberId: str | None = None

    @field_validator("signedName")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = " ".join(value.split())
        if len(value) < 2:
            raise ValueError("Type your full name to sign")
        return value


class ConsentRecordResponse(BaseModel):
    id: str
    userId: str
    patientName: str = ""
    patientEmail: str = ""
    familyMemberId: str | None = None
    subjectName: str
    onBehalf: bool
    version: int
    signedName: str
    acceptedItems: list[str]
    locale: str
    createdAt: datetime


class ConsentRecordListResponse(BaseModel):
    records: list[ConsentRecordResponse]
    total: int


class ConsentRecordDetailResponse(ConsentRecordResponse):
    """A record with the exact form text that was signed."""

    content: ConsentContent
    ipAddress: str | None = None
    userAgent: str | None = None


class AdminConsentVersionSummary(BaseModel):
    version: int
    publishedAt: datetime
    publishedBy: str | None = None
    acceptedCount: int = 0


class AdminConsentOverviewResponse(BaseModel):
    draft: ConsentContent
    # True when the draft differs from the latest published version.
    draftChanged: bool
    current: ConsentVersionResponse | None = None
    versions: list[AdminConsentVersionSummary] = Field(default_factory=list)
