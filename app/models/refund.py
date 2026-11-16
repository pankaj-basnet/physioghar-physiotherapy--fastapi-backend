from datetime import date, datetime
from typing import Literal, Optional, get_args
from pydantic import BaseModel, Field, field_validator
import re

# Where a refund can be sent. Deliberately separate from the checkout methods
# in the `payment-methods` setting: switching a method off at checkout must not
# stop patients being refunded to it.
PayoutWallet = Literal["ESEWA", "KHALTI", "FONEPAY"]
PayoutMethod = Literal[PayoutWallet, "CASH", "BANK"]
PAYOUT_WALLETS: tuple[str, ...] = get_args(PayoutWallet)
PAYOUT_METHODS: tuple[str, ...] = get_args(PayoutMethod)


class RefundCreate(BaseModel):
    patientId: str = Field(min_length=1, max_length=64)
    bookingId: str = Field(min_length=1, max_length=64)
    amount: float = Field(gt=0)
    reason: str = Field(min_length=1, max_length=32)
    #: The payment being refunded. Optional: when omitted, the booking's single
    #: settled payment is linked automatically if there is exactly one.
    paymentId: str | None = Field(default=None, max_length=64)


class PatientRefundClaim(BaseModel):
    """A patient asking for their money back. The amount is worked out by the
    server from the payment, never taken from the client."""

    paymentId: str = Field(min_length=1, max_length=64)
    reason: Literal[
        "DOUBLE_CHARGE", "WRONG_AMOUNT", "NO_SHOW", "CANCELLATION", "SERVICE_QUALITY", "OTHER"
    ]
    note: str | None = Field(default=None, max_length=300)
    #: Required for WRONG_AMOUNT; the refund is what was paid minus this.
    expectedAmount: float | None = Field(default=None, ge=0, le=1000000)
    #: A URL from POST /uploads/complaint-evidence.
    evidenceUrl: str | None = Field(default=None, max_length=300)
    refundMethod: PayoutWallet
    #: An admin pays this number by hand, so it is always needed.
    walletMobile: str | None = Field(default=None, pattern=r"^9[678]\d{8}$")
    accountHolder: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("walletMobile", mode="before")
    @classmethod
    def validate_wallet_mobile(cls, value: object) -> str:
        if not isinstance(value, str) or re.fullmatch(r"9[678]\d{8}", value) is None:
            raise ValueError("Please enter a valid number.")
        return value


class PayoutDetails(BaseModel):
    """Where to send a refund: the patient's own wallet."""

    refundMethod: PayoutWallet
    walletMobile: str = Field(pattern=r"^9[678]\d{8}$")
    accountHolder: str = Field(min_length=2, max_length=120)


class RefundUpdate(BaseModel):
    amount: float | None = Field(default=None, gt=0)
    reason: str | None = Field(default=None, max_length=32)
    status: str | None = Field(default=None, max_length=16)
    denyReason: str | None = Field(default=None, max_length=2000)


class ManualCaseCreate(BaseModel):
    patientId: str = Field(min_length=1, max_length=64)
    bookingId: str = Field(min_length=1, max_length=64)
    amount: float = Field(gt=0)
    reason: str = Field(min_length=1, max_length=32)
    assigneeId: Optional[str] = None
    notes: Optional[str] = None
    alsoCreateDispute: bool = False
    disputeCategory: Optional[str] = None
    disputePriority: Optional[str] = "Normal"
    disputeDescription: Optional[str] = None


class ManualCaseResponse(BaseModel):
    refund: dict
    complaint: dict | None = None


class AssignRequest(BaseModel):
    assigneeId: str = Field(min_length=1, max_length=200)


class RefundResponse(BaseModel):
    id: str
    patientId: str
    patient: str
    bookingId: str
    amount: float
    reason: str
    status: str
    denyReason: str | None = None
    resolvedAt: datetime | None = None
    filed: str
    assigneeId: str | None = None
    source: str | None = None
    complaintId: str | None = None
    notes: str | None = None
    paymentId: str | None = None
    patientNote: str | None = None
    evidenceUrl: str | None = None
    expectedAmount: float | None = None
    refundMethod: str | None = None
    refundWalletMobile: str | None = None
    refundBankName: str | None = None
    refundAccountName: str | None = None
    refundAccountNumber: str | None = None
    #: How the patient originally paid.
    paymentMethod: str | None = None
    #: COLLECT_DETAILS, SEND_PAYOUT, RETRY, or null when nothing is waiting.
    nextAction: str | None = None
    #: The latest payout attempt on this case.
    payout: dict | None = None
    #: An admin-opened case past the window patients are held to.
    outsideClaimWindow: bool = False

    class Config:
        from_attributes = True


class RefundListResponse(BaseModel):
    items: list[RefundResponse]
    total: int


class RefundCompleteRequest(BaseModel):
    """An admin recording the payout they made."""
    providerRefundId: str | None = Field(default=None, max_length=128)
    paidVia: PayoutMethod | None = None
    paidOn: date | None = None
    #: A URL from POST /uploads/complaint-evidence.
    proofUrl: str | None = Field(default=None, max_length=300)
    adminNote: str | None = Field(default=None, max_length=500)
    payeeNameConfirmed: bool = False


class RefundFailRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
    #: The patient's number or name was wrong: ask them for it again.
    detailsWrong: bool = False


class RefundExecutionResponse(BaseModel):
    refund: RefundResponse
    execution: dict


class RefundTransactionResponse(BaseModel):
    id: str
    provider: str
    providerRefundId: str | None = None
    amount: float
    currency: str
    status: str
    failureReason: str | None = None
    paidVia: str | None = None
    paidAt: datetime | None = None
    proofUrl: str | None = None
    adminNote: str | None = None
    claimedBy: str | None = None
    destinationMethod: str | None = None
    destinationMobile: str | None = None
    destinationName: str | None = None
    createdAt: datetime

    class Config:
        from_attributes = True


class RefundStatsResponse(BaseModel):
    pending: int
    #: Rupees actually returned to patients this month.
    refundedThisMonth: float
    disputeRate: float
    avgResolutionDays: float
    awaitingPayout: int = 0
    overdue: int = 0
