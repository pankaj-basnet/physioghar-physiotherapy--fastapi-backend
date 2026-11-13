from typing import Literal

from pydantic import BaseModel, Field


class DesignTokensPayload(BaseModel):
    tokens: dict


class SettingResponse(BaseModel):
    key: str
    jsonValue: str


class Currency(BaseModel):
    code: str
    name: str
    flag: str
    symbol: str
    rate: float


class CurrenciesPayload(BaseModel):
    currencies: list[Currency]


class PaymentMethod(BaseModel):
    id: str
    label: str = Field(min_length=1, max_length=64)
    icon: str
    #: The checkout screens group methods by these two values and drop others.
    type: Literal["nepal", "international"]
    subtype: str | None = None
    #: Admin switch. A method is offered to patients only when it is enabled
    #: *and* the server can actually take money through it.
    enabled: bool = True


class PaymentMethodsPayload(BaseModel):
    methods: list[PaymentMethod]


class PlatformFeePayload(BaseModel):
    """The patient-facing fee, as a percentage of the session fee."""

    percent: float = Field(ge=0, le=50)


class RefundPolicyPayload(BaseModel):
    """The refund rules an admin can change."""

    #: Days after the visit's scheduled date that a patient can still claim.
    claimWindowDays: int = Field(ge=1, le=365)
    #: Patient cancellations closer to the visit than this are late.
    lateCancelHours: int = Field(ge=1, le=168)
    #: The share of the session fee a late cancellation gets back.
    lateCancelRefundPercent: int = Field(ge=0, le=100)
