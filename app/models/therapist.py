from datetime import datetime
from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from app.media import first_photo_url, thumb_url
from app.models.auth import validate_dob_value
from app.models.portfolio import (
    CertificationResponse,
    DocumentSlot,
    PortfolioDocument,
    PortfolioLimits,
    PublicCertification,
    PublicWorkPhoto,
    WorkPhotoResponse,
)
from app.services.portfolio_rules import EXPERIENCE_MAX, effective_specialties
from app.services.phone import validate_phone_input
from app.models.review import ReviewPage
from app.models.visit_location import NEPAL_LAT, NEPAL_LNG


def _none_to_empty_list(value):
    """A Prisma relation that was not `include`d comes back as None."""
    return [] if value is None else value


class _CoverageChecks(BaseModel):
    """Range checks for the coverage fields a therapist may set about themselves.

    Only the values are checked; a field that is not sent is still dropped by
    the callers' `exclude_none`, as before. The box is the same generous one a
    booking's pinned point uses, so a swapped pair or a (0, 0) is refused.
    """

    @field_validator("latitude", check_fields=False)
    @classmethod
    def _latitude_in_nepal(cls, value):
        if value is not None and not NEPAL_LAT[0] <= value <= NEPAL_LAT[1]:
            raise ValueError("The service location must be in Nepal")
        return value

    @field_validator("longitude", check_fields=False)
    @classmethod
    def _longitude_in_nepal(cls, value):
        if value is not None and not NEPAL_LNG[0] <= value <= NEPAL_LNG[1]:
            raise ValueError("The service location must be in Nepal")
        return value

    @model_validator(mode="after")
    def _point_is_whole(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be sent together")
        return self


class TherapistCreate(BaseModel):
    name: str
    specialty: str
    city: str
    gender: str
    price: float
    experience: int
    bio: str


class TherapistUpdate(_CoverageChecks):
    name: str | None = None
    specialty: str | None = None
    city: str | None = None
    gender: str | None = None
    price: float | None = None
    experience: int | None = None
    bio: str | None = None

    # Where the therapist works from and how far they travel. Theirs to set:
    # it describes their own availability, not their standing on the platform.
    latitude: float | None = None
    longitude: float | None = None
    serviceRadiusKm: int | None = Field(default=None, ge=1, le=100)

    # Admin-only, enforced in the router. Whether a therapist is bookable and
    # which clinic they are listed under is the platform's call, not a claim
    # a therapist may make about themselves.
    listingType: str | None = None
    clinicId: str | None = None


class TherapistDocument(PortfolioDocument):
    pass


class TherapistProfileResponse(BaseModel):
    id: str
    userId: str
    name: str
    email: str
    phone: str
    city: str
    specialty: str
    gender: str
    dob: str | None = None
    licenseNumber: str | None = None
    price: float
    experience: int
    bio: str
    mediaUrls: str | None = None
    photo: str | None = None
    photoThumb: str | None = None
    documents: list[TherapistDocument] | None = None

    listingType: str = "BOOKABLE"
    latitude: float | None = None
    longitude: float | None = None
    serviceRadiusKm: int | None = None
    baseLocationLabel: str | None = None

    # Bio and portfolio (SCRUM-150).
    headline: str | None = None
    specialties: list[str] = []
    languages: list[str] = []
    certifications: list[CertificationResponse] = []
    workPhotos: list[WorkPhotoResponse] = []
    workPhotoConsent: bool = False

    # Prisma relations: None when the row was fetched without `include`.
    _no_relation_is_empty = field_validator(
        "certifications", "workPhotos", mode="before"
    )(_none_to_empty_list)
    documentSlots: list[DocumentSlot] = []
    limits: PortfolioLimits | None = None

    class Config:
        from_attributes = True


class TherapistProfileUpdate(_CoverageChecks):
    name: str | None = None
    phone: str | None = None
    city: str | None = None
    specialty: str | None = None
    gender: str | None = None
    # Date of birth, YYYY-MM-DD; stored on the user row.
    dob: str | None = None
    licenseNumber: str | None = None
    price: float | None = None
    experience: int | None = Field(default=None, ge=0, le=EXPERIENCE_MAX)
    bio: str | None = None
    mediaUrls: str | None = None

    # A therapist describes their own reach. Listing type and clinic are not
    # here on purpose -- those stay with admins.
    latitude: float | None = None
    longitude: float | None = None
    serviceRadiusKm: int | None = Field(default=None, ge=1, le=100)

    # Bio and portfolio (SCRUM-150). The rules that need the stored profile
    # (bio length, the allowed specialties) run in the service.
    headline: str | None = None
    specialties: list[str] | None = None
    languages: list[str] | None = None

    _check_phone = field_validator("phone")(validate_phone_input)

    @field_validator("dob")
    @classmethod
    def _check_dob(cls, v: str | None) -> str | None:
        return validate_dob_value(v)


class ClinicBrief(BaseModel):
    """Workplace details for an information-only therapist.

    Resolved through the linked clinic rather than duplicated onto the
    therapist, so hours, services and address have one source of truth.
    """

    id: str
    name: str
    area: str = ""
    city: str = ""
    address: str = ""
    phone: str = ""
    hours: str = ""
    services: list[str] = []
    latitude: float | None = None
    longitude: float | None = None

    class Config:
        from_attributes = True


class TherapistResponse(BaseModel):
    id: str
    userId: str
    name: str
    specialty: str
    city: str
    gender: str
    rating: float
    reviews: int
    price: float
    experience: int
    bio: str

    # What a patient pays per session: `price` (the therapist's rate, what they
    # earn) plus the platform fee, worked out as `/payments/process` charges
    # it. Filled by the list and profile endpoints; null when there is no price.
    platformFee: float | None = None
    totalPrice: float | None = None

    # BOOKABLE therapists expose slots and can be booked. INFO_ONLY ones are
    # directory entries visited at their workplace.
    listingType: str = "BOOKABLE"
    clinic: ClinicBrief | None = None

    # Home-visit coverage: the area's name and how far they travel. The exact
    # base point is private (see TherapistSelfResponse); a patient sees the area.
    serviceRadiusKm: int | None = None
    baseLocationLabel: str | None = None

    # HOME_VISIT, CLINIC or BOTH: which kinds of visit the therapist offers.
    workMode: str = "HOME_VISIT"

    # Only filled when the list was asked for with the patient's point
    # (`lat`/`lng`): how far the therapist is (to the nearest 0.5 km, so the
    # base point cannot be worked out), and whether the booking rule covers the
    # patient. Null when it could not be judged. Informational: the booking
    # itself is checked server-side.
    distanceKm: float | None = None
    covers: bool | None = None

    # Read from the row so the photo can be derived from it, but never
    # serialised: `mediaUrls` is a general list (documents included) and is the
    # therapist's own business, not something to hand to every visitor.
    mediaUrls: str | None = Field(default=None, exclude=True)

    createdAt: datetime
    updatedAt: datetime

    # Bio and portfolio (SCRUM-150). `specialties` and `languages` come with
    # the row; the rest is filled by `GET /therapists/{id}` only (null / empty
    # in lists): `verified` is the account being approved, certifications are
    # those the therapist chose to show, never with their file.
    headline: str | None = None
    specialties: list[str] = []
    languages: list[str] = []
    verified: bool | None = None
    certifications: list[PublicCertification] = []
    workPhotos: list[PublicWorkPhoto] = []

    # These are Prisma relations: a row fetched without `include` carries None.
    _no_relation_is_empty = field_validator(
        "certifications", "workPhotos", mode="before"
    )(_none_to_empty_list)

    @model_validator(mode="after")
    def _specialties_start_with_the_specialty(self):
        self.specialties = effective_specialties(self.specialties, self.specialty)
        return self

    @computed_field
    @property
    def photo(self) -> str | None:
        """The profile photo -- at most 1024px -- for a profile page."""
        return first_photo_url(self.mediaUrls)

    @computed_field
    @property
    def photoThumb(self) -> str | None:
        """A 256px square of it, for lists and cards. Prefer this wherever the
        photo is drawn small."""
        return thumb_url(self.photo)

    class Config:
        from_attributes = True


class TherapistSelfResponse(TherapistResponse):
    """`GET /therapists/me`: the public shape plus what only the owner sees."""

    email: str | None = None
    dob: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class TherapistListResponse(BaseModel):
    therapists: list[TherapistResponse]
    total: int


class TodaySessionData(BaseModel):
    id: str
    time: str
    patient: str
    patientId: str
    address: str
    latitude: float | None = None
    longitude: float | None = None
    landmark: str | None = None
    outsideServiceArea: bool = False
    noResponse: bool = False
    # SCRUM-130, see SessionResponse.
    patientConfirmedAt: datetime | None = None
    completionDisputed: bool = False
    awaitingConfirmation: bool = False
    type: str
    status: str
    # The raw SessionStatus alongside the display label above, so the therapist
    # UI can tell a running visit from one that has not begun yet.
    statusCode: str = ""
    # The visit's timer, as on SessionResponse.
    startedAt: datetime | None = None
    endedAt: datetime | None = None
    durationMinutes: int | None = None
    plannedMinutes: int | None = None
    # The patient's photo and its 256px square, for the schedule row. Null when
    # they have none.
    patientPhoto: str | None = None
    patientPhotoThumb: str | None = None


class RecentUploadData(BaseModel):
    id: str
    patient: str
    kind: str
    title: str
    content: str
    files: list[str]
    date: str


class PublicProfileData(BaseModel):
    name: str
    specialty: str
    experience: int
    rating: float
    totalReviews: int


class RecentRatingData(BaseModel):
    id: str
    name: str
    stars: int
    text: str
    # The reviewer's photo, for the therapist they reviewed -- who has, by
    # definition, a booking with them. Null otherwise.
    photo: str | None = None
    photoThumb: str | None = None


class TherapistReviewItem(BaseModel):
    id: str
    # "Asha R.": the first name and the initial of the last.
    name: str
    stars: int
    text: str
    createdAt: datetime
    # The reviewer's photo, for the therapist they reviewed. Null when they have
    # none, or when the review does not sit on a real booking.
    photo: str | None = None
    photoThumb: str | None = None


class TherapistReviewsResponse(ReviewPage):
    # The ratings page above is what current clients read; these three are the
    # shape released apps still read.
    reviews: list[TherapistReviewItem]
    total: int
    averageRating: float = 0.0


class TherapistDashboardResponse(BaseModel):
    name: str
    sessionsThisWeek: int
    totalPatients: int
    earningsThisMonth: float
    averageRating: float
    todaySessions: list[TodaySessionData]
    recentUploads: list[RecentUploadData]
    publicProfile: PublicProfileData
    recentRatings: list[RecentRatingData]
    referralCode: str
    referralLink: str
