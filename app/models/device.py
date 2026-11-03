from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DeviceRegisterRequest(BaseModel):
    token: str = Field(min_length=20, max_length=4096)
    platform: Literal["android", "ios"]
    locale: str = Field(default="en", max_length=16)
    appVersion: str | None = Field(default=None, max_length=32)


class DeviceUnregisterRequest(BaseModel):
    token: str = Field(min_length=20, max_length=4096)


class DeviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    platform: str
    locale: str
    createdAt: datetime
