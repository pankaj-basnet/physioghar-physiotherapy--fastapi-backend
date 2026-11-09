from datetime import datetime

from pydantic import BaseModel, Field, field_validator, model_validator


def _checked_tags(tags: list[str] | None) -> list[str] | None:
    # Imported here: the rules module sits behind the services package, which
    # imports these models.
    from app.services.review_rules import validate_tags

    return None if tags is None else validate_tags(tags)


class ReviewCreate(BaseModel):
    # Released apps post `therapistId` instead of `sessionId`; the route then
    # picks that therapist's most recent visit that can still be rated.
    sessionId: str | None = Field(default=None, min_length=1, max_length=64)
    therapistId: str | None = Field(default=None, min_length=1, max_length=64)
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)
    tags: list[str] = Field(default_factory=list)
    showName: bool = False

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, tags):
        return _checked_tags(tags)

    @model_validator(mode="after")
    def _needs_a_target(self):
        if not self.sessionId and not self.therapistId:
            raise ValueError("sessionId is required")
        return self


class ReviewUpdate(BaseModel):
    """Only the fields that are sent change; `comment: null` clears it."""

    rating: int | None = Field(default=None, ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)
    tags: list[str] | None = None
    showName: bool | None = None

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, tags):
        return _checked_tags(tags)

    @model_validator(mode="after")
    def _sent_fields_are_not_null(self):
        sent = self.model_fields_set
        if not sent:
            raise ValueError("Nothing to update")
        for name in ("rating", "tags", "showName"):
            if name in sent and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class TherapistToRate(BaseModel):
    sessionId: str
    therapistId: str
    therapistName: str
    therapistPhoto: str | None = None
    sessionDate: datetime
    sessionType: str
    rateUntil: datetime


class ReviewResponse(BaseModel):
    id: str
    sessionId: str
    patientId: str
    therapistId: str
    therapistName: str = ""
    rating: int
    comment: str | None = None
    tags: list[str] = []
    showName: bool = False
    createdAt: datetime
    editedAt: datetime | None = None
    editableUntil: datetime
    canEdit: bool


class ReviewListResponse(BaseModel):
    reviews: list[ReviewResponse]
    total: int


class TagCount(BaseModel):
    tag: str
    count: int


class ReviewSummary(BaseModel):
    average: float
    count: int
    # Always all five keys, "5" down to "1".
    distribution: dict[str, int]
    topTags: list[TagCount]


class ReviewItem(BaseModel):
    id: str
    rating: int
    comment: str | None = None
    tags: list[str] = []
    # "Verified patient", or the first name and last initial when the reviewer
    # chose to show it.
    displayName: str
    verifiedVisit: bool = True
    createdAt: datetime


class ReviewPage(BaseModel):
    summary: ReviewSummary
    items: list[ReviewItem]
    # Opaque; pass it back as `cursor` for the next page. Null on the last one.
    nextCursor: str | None = None
