from datetime import datetime
from pydantic import BaseModel, Field

from app.models.visit_location import VisitLocation
from enum import Enum


class BookingFor(str, Enum):
    SELF = "SELF"
    OTHER = "OTHER"


class PaymentCreate(BaseModel):
    amount: float = Field(ge=0, le=1000000)
    method: str = Field(default="CASH", max_length=32)
    sessionId: str | None = Field(default=None, max_length=64)
    currency: str = Field(default="NPR", max_length=8)
    platformFee: float = Field(default=0, ge=0, le=1000000)
    paymentType: str | None = Field(default=None, max_length=32)
    transactionRef: str | None = Field(default=None, max_length=128)
    cardLast4: str | None = Field(default=None, max_length=4)
    walletMobile: str | None = Field(default=None, max_length=20)
    billingCountry: str | None = Field(default=None, max_length=8)


class PaymentResponse(BaseModel):
    id: str
    userId: str
    amount: float
    status: str
    method: str
    sessionId: str | None = None
    currency: str = "NPR"
    platformFee: float = 0
    paymentType: str | None = None
    transactionRef: str | None = None
    cardLast4: str | None = None
    walletMobile: str | None = None
    billingCountry: str | None = None
    createdAt: datetime
    updatedAt: datetime

    class Config:
        from_attributes = True


class PaymentListResponse(BaseModel):
    payments: list[PaymentResponse]
    total: int


class BookingPaymentRequest(VisitLocation):
    therapistId: str = Field(min_length=1, max_length=64)
    date: datetime
    time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    type: str = Field(default="HOME_VISIT", max_length=32)
    address: str = Field(min_length=1, max_length=500)
    fee: float = Field(ge=0, le=1000000)
    notes: str | None = Field(default=None, max_length=2000)
    healthCondition: str | None = Field(default=None, max_length=2000)
    bookingFor :BookingFor = Field(...)
    hasPrescription: bool = Field(default=False)
    prescriptionUrl: str | None = None
    recipientName: str | None = None
    recipientPhone: str | None = None
    recipientAddress: str | None = None
    recipientLatitude: float | None = None
    recipientLongitude: float | None = None

    familyMemberId: str | None = Field(default=None, max_length=64)
    currency: str = Field(default="NPR", max_length=8)
    paymentMethod: str = Field(default="CASH", max_length=32)
    paymentType: str | None = Field(default=None, max_length=32)
    platformFee: float = Field(default=0, ge=0, le=1000000)
    transactionRef: str | None = Field(default=None, max_length=128)
    cardLast4: str | None = Field(default=None, max_length=4)
    walletMobile: str | None = Field(default=None, max_length=20)
    billingCountry: str | None = Field(default=None, max_length=8)
    #: Points to spend on this booking. Applied by the server, so the amount
    #: charged already has them taken off (they used to be applied after the
    #: payment was created, which left the patient charged in full).
    pointsToUse: int = Field(default=0, ge=0, le=1_000_000)


class SessionPaymentResponse(BaseModel):
    id: str
    therapistId: str
    therapistName: str = ""
    patientId: str
    patientName: str = ""
    patientPhone: str = ""
    familyMemberId: str | None = None
    familyMemberName: str | None = None
    date: datetime
    time: str
    type: str
    status: str
    address: str
    latitude: float | None = None
    longitude: float | None = None
    landmark: str | None = None
    fee: float
    notes: str | None = None
    healthCondition: str | None = Field(default=None, max_length=2000)
    bookingFor :BookingFor = Field(...)
    hasPrescription: bool = Field(default=False)
    prescriptionUrl: str | None = None
    recipientName: str | None = None
    recipientPhone: str | None = None
    recipientAddress: str | None = None
    recipientLatitude: float | None = None
    recipientLongitude: float | None = None
    createdAt: datetime
    updatedAt: datetime

    class Config:
        from_attributes = True


class GatewayInitiationResponse(BaseModel):
    """Describes how the client should start a payment on the gateway."""
    type: str
    url: str | None = None
    formFields: dict | None = None
    expiresAt: datetime | None = None


class BookingPaymentResponse(BaseModel):
    session: SessionPaymentResponse
    payment: PaymentResponse
    initiation: GatewayInitiationResponse | None = None


class PaymentConfirmRequest(BaseModel):
    """Payload sent by the webhook route handler to trigger a server-side
    verification of the gateway callback."""
    params: dict = Field(default_factory=dict)


class PaymentConfirmResponse(BaseModel):
    payment: PaymentResponse
    result: str
