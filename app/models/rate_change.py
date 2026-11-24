from typing import Literal

from pydantic import BaseModel, Field

RateReasonCode = Literal["MORE_EXPERIENCE", "NEW_CERTIFICATION", "HIGH_DEMAND", "OTHER"]


class RateChangeRequestCreate(BaseModel):
    rate_to: float = Field(description="Requested per-session fee in whole NPR")
    # The apps send a reason chip and optional details. Older web builds send a
    # free-text `reason` alone; it is read only when there is no reasonCode.
    reasonCode: RateReasonCode | None = None
    details: str | None = None
    reason: str | None = None


class RateChangeDecision(BaseModel):
    adminNotes: str | None = Field(default=None, max_length=500)


class RateChangeRequestResponse(BaseModel):
    id: str
    therapistId: str
    therapistName: str | None = None
    therapistEmail: str | None = None
    rateFrom: float
    rateTo: float
    reason: str
    status: str
    adminNotes: str | None = None
    createdAt: str
    reasonCode: str | None = None
    details: str | None = None
    # The therapist's live rate, so a queue row shows when it moved since filing.
    currentRate: float | None = None
    percentChange: float | None = None
    decidedAt: str | None = None
    decidedBy: str | None = None


class RateChangeListResponse(BaseModel):
    items: list[RateChangeRequestResponse]
    total: int


class RateChangeCurrentResponse(BaseModel):
    currentRate: float
    minRate: int
    maxRate: int
    pending: RateChangeRequestResponse | None = None
    # The latest decided request, only while it is recent enough to be news.
    lastDecision: RateChangeRequestResponse | None = None
