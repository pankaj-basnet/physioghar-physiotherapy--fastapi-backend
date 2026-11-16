from datetime import datetime
from pydantic import BaseModel, Field

from app.models.visit_location import VisitLocation


class SessionCreate(VisitLocation):
    therapistId: str = Field(min_length=1, max_length=64)
    date: datetime
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    type: str = Field(default="HOME_VISIT", max_length=32)
    address: str = Field(min_length=1, max_length=500)
    fee: float = Field(ge=0, le=1000000)
    familyMemberId: str | None = Field(default=None, max_length=64)
    notes: str | None = Field(default=None, max_length=2000)
    healthCondition: str | None = Field(default=None, max_length=2000)


class SessionUpdate(BaseModel):
    status: str | None = Field(default=None, max_length=32)
    date: datetime | None = None
    time: str | None = Field(default=None, max_length=10)
    notes: str | None = Field(default=None, max_length=2000)
    healthCondition: str | None = Field(default=None, max_length=2000)
    cancellationReason: str | None = Field(default=None, max_length=32)


class MyReview(BaseModel):
    id: str
    rating: int
    editableUntil: datetime
    canEdit: bool


class SessionResponse(BaseModel):
    id: str
    therapistId: str
    therapistName: str = ""
    therapistSpecialty: str = ""
    therapistLicenseNumber: str = ""
    # The therapist's public profile photo: the 256px square for a card, and the
    # larger one for a detail view. Null when they have not set one.
    therapistPhoto: str | None = None
    therapistPhotoThumb: str | None = None
    patientId: str
    patientName: str = ""
    patientPhone: str = ""
    # Only filled on a therapist's own views, where the patient is already named
    # and phoned; null everywhere else. `patientPhotoThumb` is the 256px square
    # for lists, `patientPhoto` the larger one for a detail view.
    patientPhoto: str | None = None
    patientPhotoThumb: str | None = None
    familyMemberId: str | None = None
    familyMemberName: str | None = None
    date: datetime
    time: str
    type: str
    status: str
    address: str
    # The pinned point and landmark for a home visit; null when the patient only
    # typed an address, and the point is null on a cancelled or unpaid session.
    latitude: float | None = None
    longitude: float | None = None
    landmark: str | None = None
    # True when the patient booked a therapist who does not cover their area
    # (they confirmed `allowOutsideArea`); the therapist can decline.
    outsideServiceArea: bool = False
    # Derived, not stored: still SCHEDULED an hour after its start with no word
    # from the therapist (SCRUM-126). The status itself is left as it is.
    noResponse: bool = False
    # SCRUM-130: the patient's word on a completed visit. `awaitingConfirmation`
    # is completed + no answer yet, and is what the "Did your visit happen?"
    # card keys on. Cash visits carry it too (tracking only, no payout effect).
    patientConfirmedAt: datetime | None = None
    completionDisputed: bool = False
    awaitingConfirmation: bool = False
    fee: float
    notes: str | None = None
    healthCondition: str | None = None
    # Whether the therapist filed session notes / a progress card for this
    # visit (see PUT /reports/session/{id}). Only filled on the therapist's own
    # session list; false everywhere else.
    hasNotes: bool = False
    hasProgressCard: bool = False
    # Links to the file through the prescription route, which does its own
    # access check; the link alone grants nothing.
    prescriptionUrl: str | None = None
    prescriptionFileName: str | None = None
    careRecipientName: str | None = None
    careRecipientPhone: str | None = None
    # The visit's timer. `startedAt`/`endedAt` are UTC instants (render them in
    # Nepal time); `durationMinutes` is the actual length once it has ended.
    # `plannedMinutes` is the booked slot length snapshotted at start, shown as
    # an "over the planned time" hint and never used to stop the timer.
    startedAt: datetime | None = None
    endedAt: datetime | None = None
    durationMinutes: int | None = None
    plannedMinutes: int | None = None
    # How the visit was/will be paid for: the latest Payment row's method
    # ("ESEWA", "KHALTI", "CASH", ...) and status ("COMPLETED", "PENDING", ...).
    # Empty when no payment was ever recorded for the session.
    paymentMethod: str = ""
    paymentStatus: str = ""
    # What the patient can do about rating the visit, filled in on the lists and
    # the detail a patient reads: NONE (not completed, or not a patient's view),
    # RATABLE, RATED or CLOSED. `rateUntil` is the last moment to rate.
    reviewState: str = "NONE"
    rateUntil: datetime | None = None
    myReview: MyReview | None = None
    createdAt: datetime
    updatedAt: datetime

    class Config:
        from_attributes = True


class SessionListResponse(BaseModel):
    sessions: list[SessionResponse]
    total: int


class DisputeCompletionRequest(BaseModel):
    """Body of `POST /sessions/{id}/dispute-completion`; the note is optional."""

    description: str | None = Field(default=None, max_length=500)


class DisputeCompletionResponse(BaseModel):
    session: SessionResponse
    # The complaint filed for support; null if it could not be filed (the
    # dispute itself is still recorded on the visit).
    complaintId: str | None = None


class RescheduleRequest(BaseModel):
    newDate: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    newTime: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
