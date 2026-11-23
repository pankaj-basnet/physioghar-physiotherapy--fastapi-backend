from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.phone import validate_phone_input


def _to_camel(s: str) -> str:
    parts = s.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


class _CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=_to_camel, populate_by_name=True)


class AdminDashboardStats(_CamelModel):
    total_therapists: int
    total_patients: int
    sessions_this_week: int
    pending_verifications: int


class AdminEarningsResponse(_CamelModel):
    platform_earnings: float
    description: str


class AdminEarningsTrendPoint(_CamelModel):
    label: str
    amount: float


class AdminEarningsTrendResponse(_CamelModel):
    daily: list[AdminEarningsTrendPoint]
    weekly: list[AdminEarningsTrendPoint]
    monthly: list[AdminEarningsTrendPoint]


class AdminRecentActivity(_CamelModel):
    id: str
    patient_name: str
    therapist_name: str
    type: str
    timestamp: str


class AdminTherapistDocument(BaseModel):
    id: str
    documentType: str | None = None
    documentUrl: str | None = None
    fileName: str | None = None
    fileSize: int | None = None
    status: str | None = None
    note: str | None = None


class AdminTherapistData(BaseModel):
    id: str
    name: str
    city: str
    specialty: str
    rating: float
    sessions: int
    status: str
    joined: str
    isActive: bool
    phone: str | None = None
    email: str | None = None
    gender: str | None = None
    price: float | None = None
    experience: int | None = None
    bio: str | None = None
    mediaUrls: str | None = None
    photo: str | None = None
    photoThumb: str | None = None
    documents: list[AdminTherapistDocument] | None = None

    # Listing and coverage. clinicName is denormalised so the table can show
    # the workplace without a second request per row.
    listingType: str = "BOOKABLE"
    clinicId: str | None = None
    clinicName: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    serviceRadiusKm: int | None = None

    class Config:
        from_attributes = True


class AdminTherapistListResponse(BaseModel):
    items: list[AdminTherapistData]
    total: int


class AdminTherapistUpdate(BaseModel):
    name: str | None = None
    city: str | None = None
    specialty: str | None = None
    phone: str | None = None
    email: str | None = None
    status: str | None = None
    isActive: bool | None = None
    gender: str | None = None
    price: float | None = None
    experience: int | None = None
    bio: str | None = None

    # Whether the therapist can be booked, where they work from, and how far
    # they travel. Admin-only by virtue of the route.
    listingType: str | None = None
    clinicId: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    serviceRadiusKm: int | None = None

    _check_phone = field_validator("phone")(validate_phone_input)


class AdminRejectRequest(BaseModel):
    note: str = ""


class AdminPatientData(BaseModel):
    id: str
    name: str
    city: str
    sessions: int
    therapist: str
    therapistId: str
    joined: str
    isActive: bool
    phone: str | None = None
    email: str | None = None
    # Full patient profile — admins see everything the patient set at
    # onboarding/signup, and are the only ones allowed to change the
    # immutable fields (phone, email, dob, gender).
    photo: str | None = None
    address: str | None = None
    history: str | None = None
    dob: str | None = None
    age: int | None = None
    gender: str | None = None
    condition: str | None = None
    emergencyName: str | None = None
    emergencyRelation: str | None = None
    emergencyPhone: str | None = None
    notifEmail: bool | None = None
    notifSms: bool | None = None

    class Config:
        from_attributes = True


class AdminPatientListResponse(BaseModel):
    items: list[AdminPatientData]
    total: int


class AdminPatientUpdate(BaseModel):
    name: str | None = None
    city: str | None = None
    phone: str | None = None
    email: str | None = None
    isActive: bool | None = None
    # Only an admin can edit the patient-wide info (incl. the fields the
    # patient themselves can no longer change).
    address: str | None = None
    history: str | None = None
    dob: str | None = None
    gender: str | None = None
    condition: str | None = None
    emergencyName: str | None = None
    emergencyRelation: str | None = None
    emergencyPhone: str | None = None
    notifEmail: bool | None = None
    notifSms: bool | None = None

    _check_phone = field_validator("phone")(validate_phone_input)


class AdminBookingData(BaseModel):
    id: str
    patient: str
    patientId: str
    patientPhone: str = ""
    therapist: str
    therapistId: str
    therapistPhone: str = ""
    date: str
    originalTime: str
    sessionType: str
    status: str
    paymentStatus: str = ""
    paymentMethod: str = ""
    rawStatus: str = ""
    outsideServiceArea: bool = False
    noResponse: bool = False
    # SCRUM-130, see SessionResponse.
    patientConfirmedAt: datetime | None = None
    completionDisputed: bool = False
    awaitingConfirmation: bool = False

    class Config:
        from_attributes = True


class AdminCompletionUpdate(BaseModel):
    """Body of `PUT /admin/bookings/{id}/completion`."""

    confirmed: bool


class AdminBookingListResponse(BaseModel):
    items: list[AdminBookingData]
    total: int


class AdminPerformanceData(BaseModel):
    id: str
    name: str
    avgRating: float
    sessions: int
    reviews: int
    trend: float
    linkedComplaints: int
    status: str

    class Config:
        from_attributes = True


class AdminPerformanceListResponse(BaseModel):
    items: list[AdminPerformanceData]
    total: int


class AdminPerformanceUpdate(BaseModel):
    name: str | None = None
    avgRating: float | None = None
    sessions: int | None = None
    reviews: int | None = None
    trend: float | None = None
    linkedComplaints: int | None = None
    status: str | None = None

### This is the model for the admin to view the therapist report sent to the patient


class AdminReportData(_CamelModel):
    id: str
    patient_id: str | None = None
    patient_name: str | None = None
    therapist_id: str | None = None
    therapist_name: str | None = None
    session_id: str | None = None
    title: str
    content: str
    file_url: str | None = None
    created_at: str
    updated_at: str


class AdminReportListResponse(_CamelModel):
    items: list[AdminReportData]
    total: int


class ScheduleReviewRequest(BaseModel):
    date: str
    adminId: str
    notes: str = ""


class ResolveRequest(BaseModel):
    note: str = ""
    reviewBy: str = ""


class RemoveFromTeamRequest(BaseModel):
    reason: str = ""


class AdminRescheduleRequestData(BaseModel):
    id: str
    patient: str
    patientId: str
    patientPhone: str = ""
    therapist: str
    therapistId: str
    date: str
    time: str
    sessionType: str
    address: str = ""
    fee: float = 0
    # RESCHEDULE_REQUESTED or DECLINE_REQUESTED
    requestType: str
    reason: str = ""
    # The slot the therapist proposed (reschedule requests only), "" if none.
    proposedDate: str = ""
    proposedTime: str = ""
    # When the request was filed: the row's last write, which no other flow
    # touches while the visit waits on admin. ISO 8601, UTC.
    requestedAt: str = ""


class AdminRescheduleRequestListResponse(BaseModel):
    items: list[AdminRescheduleRequestData]
    total: int


class AdminResolveRescheduleRequest(BaseModel):
    # "approve" or "decline"
    action: str
    newDate: str | None = None
    newTime: str | None = None
    # Optional explanation sent to the therapist when the request is declined.
    note: str | None = Field(default=None, max_length=500)


class AdminSessionResetRequest(BaseModel):
    reason: str | None = None


class AdminCreateTherapistRequest(BaseModel):
    name: str
    email: str
    password: str
    phone: str | None = None
    city: str
    specialty: str
    gender: str
    price: float
    experience: int
    bio: str = ""
    citizenshipNumber: str | None = None
    panNumber: str | None = None
    medicalLicenseUrl: str | None = None
    certificateUrl: str | None = None

    _check_phone = field_validator("phone")(validate_phone_input)


class AdminTherapistCreatedResponse(BaseModel):
    id: str
    userId: str
    name: str
    email: str
    phone: str | None = None
    city: str
    specialty: str
    gender: str
    price: float
    experience: int
    bio: str
    createdAt: str
    updatedAt: str


class AdminRunningVisitData(_CamelModel):
    """One visit whose clock is running, as the admin operations screen sees it."""

    id: str
    patient: str
    patient_id: str
    patient_phone: str = ""
    therapist: str
    therapist_id: str
    therapist_phone: str = ""
    date: str
    time: str
    session_type: str
    started_at: str | None = None
    elapsed_minutes: int | None = None
    planned_minutes: int | None = None
    overrun_minutes: int = 0


class AdminRunningVisitListResponse(_CamelModel):
    items: list[AdminRunningVisitData]
    total: int
