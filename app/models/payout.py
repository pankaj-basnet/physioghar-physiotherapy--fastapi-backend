from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.services.payout_accounts import (
    account_label,
    mask_number,
    normalize_account,
)

IN_PROGRESS = "IN_PROGRESS"


class PayoutAccountCreate(BaseModel):
    type: Literal["ESEWA", "KHALTI", "BANK"]
    number: str = Field(max_length=40)
    bankName: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _normalize(self):
        self.number, self.bankName = normalize_account(
            self.type, self.number, self.bankName
        )
        return self


class PayoutAccountOut(BaseModel):
    id: str
    type: str
    label: str
    maskedNumber: str
    bankName: str | None = None
    createdAt: datetime


def payout_account_out(account) -> PayoutAccountOut:
    return PayoutAccountOut(
        id=account.id,
        type=account.type,
        label=account_label(account.type, account.bankName),
        maskedNumber=mask_number(account.type, account.number),
        bankName=account.bankName,
        createdAt=account.createdAt,
    )


class PayoutRequestCreate(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    accountId: str = Field(min_length=1, max_length=64)
    idempotencyKey: str = Field(min_length=1, max_length=100)


def money(value) -> float:
    """A stored Decimal as a JSON number (two decimals at most)."""
    return float(value)


class PayoutAccountSnapshot(BaseModel):
    type: str
    label: str
    maskedNumber: str


class PayoutOut(BaseModel):
    id: str
    reference: str
    amount: float
    status: str
    displayStatus: str
    account: PayoutAccountSnapshot
    requestedAt: datetime
    approvedAt: datetime | None = None
    paidAt: datetime | None = None
    rejectedAt: datetime | None = None
    rejectReason: str | None = None
    paidReference: str | None = None


def display_status(status: str) -> str:
    """REQUESTED and APPROVED are one step to the therapist: in progress."""
    return IN_PROGRESS if status in ("REQUESTED", "APPROVED") else status


def payout_fields(request) -> dict:
    """The `PayoutOut` fields of a request, from its own snapshot of the account."""
    return {
        "id": request.id,
        "reference": request.reference,
        "amount": money(request.amount),
        "status": request.status,
        "displayStatus": display_status(request.status),
        "account": PayoutAccountSnapshot(
            type=request.accountType,
            label=request.accountLabel,
            maskedNumber=mask_number(request.accountType, request.accountNumber),
        ),
        "requestedAt": request.requestedAt,
        "approvedAt": request.approvedAt,
        "paidAt": request.paidAt,
        "rejectedAt": request.rejectedAt,
        "rejectReason": request.rejectReason,
        "paidReference": request.paidReference,
    }


def payout_out(request) -> PayoutOut:
    return PayoutOut(**payout_fields(request))


class PayoutLimits(BaseModel):
    min: int
    max: int


class MonthlyEarnings(BaseModel):
    month: str
    amount: float
    partial: bool
    #: The referral-bonus part of `amount`.
    bonus: float = 0.0
    #: The cash-collected part of `amount`.
    cash: float = 0.0


class EarningsSummary(BaseModel):
    available: float
    totalEarned: float
    withdrawn: float
    inProgress: float
    onHold: float
    #: The referral-bonus parts of `totalEarned` and `onHold`.
    bonusEarned: float = 0.0
    bonusOnHold: float = 0.0
    #: Fees of completed visits paid in cash/manually, included in `totalEarned`.
    #: Already in the therapist's hand, so never part of `available`.
    cashEarned: float = 0.0
    holdDays: int
    limits: PayoutLimits
    monthly: list[MonthlyEarnings]
    recentPayouts: list[PayoutOut]


class TimelineStep(BaseModel):
    step: str
    at: datetime | None = None
    state: str


class PayoutDetail(PayoutOut):
    timeline: list[TimelineStep]


class PayoutCounts(BaseModel):
    all: int
    inProgress: int
    paid: int
    rejected: int


class PayoutList(BaseModel):
    items: list[PayoutOut]
    counts: PayoutCounts
    totalPaidOut: float
    available: float
    nextCursor: str | None = None


# -- Admin queue --


class AdminTherapistBrief(BaseModel):
    id: str
    name: str
    email: str


class AdminQueueItem(BaseModel):
    id: str
    reference: str
    therapist: AdminTherapistBrief
    amount: float
    status: str
    accountType: str
    accountLabel: str
    maskedNumber: str
    requestedAt: datetime


class AdminQueueCounts(BaseModel):
    all: int
    requested: int
    approved: int
    paid: int
    rejected: int


class AdminQueue(BaseModel):
    items: list[AdminQueueItem]
    counts: AdminQueueCounts
    nextCursor: str | None = None


class AdminTherapistDetail(AdminTherapistBrief):
    phone: str | None = None
    profileName: str


class AdminAccount(BaseModel):
    type: str
    label: str
    number: str
    bankName: str | None = None


class AdminActor(BaseModel):
    id: str
    name: str


class TherapistBalance(BaseModel):
    available: float
    totalEarned: float
    withdrawn: float
    inProgress: float


class AdminPayoutDetail(PayoutOut):
    """`PayoutOut`, but the account carries its full number: only admins see it."""

    account: AdminAccount
    therapist: AdminTherapistDetail
    approvedBy: AdminActor | None = None
    paidBy: AdminActor | None = None
    rejectedBy: AdminActor | None = None
    therapistBalance: TherapistBalance


class MarkPaidRequest(BaseModel):
    paidReference: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None


class RejectRequest(BaseModel):
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=5, max_length=300)
    ]
