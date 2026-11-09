from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.services.payout_accounts import (
    account_label,
    mask_number,
    normalize_account,
)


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
