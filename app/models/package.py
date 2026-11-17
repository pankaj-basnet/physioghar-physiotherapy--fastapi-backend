from datetime import datetime

from pydantic import BaseModel, Field

from app.models.payment import GatewayInitiationResponse, PaymentResponse


class PackageDuration(BaseModel):
    weeks: int = Field(ge=1, le=52)
    sessions: int = Field(ge=1, le=366)
    sessionsPerWeek: int = Field(ge=1, le=7)
    price: int = Field(ge=0)


class PackagePlanStage(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=1000)


class PackageCreate(BaseModel):
    name: str
    tag: str
    icon: str = "Brain"
    price: int
    cadence: str
    blurb: str
    points: list[str]
    durationOptions: list[PackageDuration] = []
    weeklyPlan: list[PackagePlanStage] = []
    specialties: list[str] = Field(default=[], max_length=20)
    #: Months a purchase stays usable after payment; unused sessions are
    #: forfeited after that.
    validityMonths: int = Field(default=2, ge=1, le=24)
    featured: bool = False
    sortOrder: int = 0
    isActive: bool = True


class PackageUpdate(BaseModel):
    name: str | None = None
    tag: str | None = None
    icon: str | None = None
    price: int | None = None
    cadence: str | None = None
    blurb: str | None = None
    points: list[str] | None = None
    durationOptions: list[PackageDuration] | None = None
    weeklyPlan: list[PackagePlanStage] | None = None
    specialties: list[str] | None = Field(default=None, max_length=20)
    validityMonths: int | None = Field(default=None, ge=1, le=24)
    featured: bool | None = None
    sortOrder: int | None = None
    isActive: bool | None = None


class PackageResponse(BaseModel):
    id: str
    name: str
    tag: str
    icon: str
    price: int
    cadence: str
    blurb: str
    points: list[str]
    durationOptions: list[PackageDuration] = []
    weeklyPlan: list[PackagePlanStage] = []
    specialties: list[str] = []
    validityMonths: int = 2
    featured: bool
    sortOrder: int
    isActive: bool
    createdAt: datetime
    updatedAt: datetime

    class Config:
        from_attributes = True


class PackageListResponse(BaseModel):
    packages: list[PackageResponse]
    total: int


class PackageCartRequest(BaseModel):
    packageId: str = Field(min_length=1, max_length=64)
    weeks: int = Field(ge=1, le=52)


class PackageCartUpdate(BaseModel):
    weeks: int = Field(ge=1, le=52)


class PurchaseSession(BaseModel):
    id: str
    date: datetime
    time: str
    status: str

    class Config:
        from_attributes = True


class PackagePurchaseResponse(BaseModel):
    id: str
    packageId: str | None = None
    packageName: str
    weeks: int
    sessionsTotal: int
    sessionsPerWeek: int
    sessionsToSchedule: int = 0
    sessionsCompleted: int = 0
    price: int
    discount: int
    amount: int
    status: str
    paymentId: str | None = None
    paymentMethod: str | None = None
    voucherCode: str | None = None
    voucherTitle: str | None = None
    holdExpiresAt: datetime | None = None
    purchasedAt: datetime | None = None
    #: When unused sessions are forfeited. Set once the package is paid for.
    expiresAt: datetime | None = None
    therapistId: str | None = None
    therapistName: str | None = None
    startDate: datetime | None = None
    endDate: datetime | None = None
    weekdays: list[str] = []
    visitTime: str | None = None
    sessions: list[PurchaseSession] = []


class PackagePurchaseListResponse(BaseModel):
    purchases: list[PackagePurchaseResponse]


class PackageCheckoutRequest(BaseModel):
    paymentMethod: str = Field(min_length=1, max_length=32)
    voucherCode: str | None = Field(default=None, max_length=32)


class PackageCheckoutResponse(BaseModel):
    purchase: PackagePurchaseResponse
    payment: PaymentResponse
    initiation: GatewayInitiationResponse | None = None


class PackageCancelResponse(BaseModel):
    id: str
    status: str
    visitsCancelled: int
    visitsCompleted: int
    #: The case opened for the unused visits. Null when nothing was paid.
    refundId: str | None = None
    refundAmount: float = 0


class TherapistChoice(BaseModel):
    id: str
    name: str
    specialty: str
    city: str
    rating: float
    reviews: int
    experience: int
    photo: str | None = None
    days: list[str] = []
    firstTime: str | None = None
    lastTime: str | None = None


class TherapistChoiceList(BaseModel):
    therapists: list[TherapistChoice]


WEEKDAY_PATTERN = r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun)$"


class PackageScheduleRequest(BaseModel):
    therapistId: str | None = Field(default=None, max_length=64)
    startDate: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    weekdays: list[str] = Field(min_length=1, max_length=7)
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    address: str = Field(min_length=1, max_length=500)
    landmark: str | None = Field(default=None, max_length=300)
    healthCondition: str | None = Field(default=None, max_length=2000)
    # Send the schedule even though the therapist is outside the patient's area
    # (the answer to a 422 OUTSIDE_SERVICE_AREA).
    allowOutsideArea: bool = False


class PackageScheduleOptions(BaseModel):
    dates: list[str]
    endDate: str
    times: list[str]
