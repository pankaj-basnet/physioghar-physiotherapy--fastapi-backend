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
    label: str
    icon: str
    type: str
    subtype: str | None = None
    #: Admin switch. A method is offered to patients only when it is enabled
    #: *and* the server can actually take money through it.
    enabled: bool = True


class PaymentMethodsPayload(BaseModel):
    methods: list[PaymentMethod]


class PlatformFeePayload(BaseModel):
    """The patient-facing fee, as a percentage of the session fee."""

    percent: float = Field(ge=0, le=50)
