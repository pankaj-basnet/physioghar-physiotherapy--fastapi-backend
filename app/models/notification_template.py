import unicodedata
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, StringConstraints


def _no_control_characters(value: str) -> str:
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError("must not contain control characters")
    return value


Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
    AfterValidator(_no_control_characters),
]
Body = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
    AfterValidator(_no_control_characters),
]


class NotificationCopy(BaseModel):
    """The text of one template, for saving or previewing."""

    title: Title
    body: Body


class NotificationPushSwitch(BaseModel):
    pushEnabled: bool


class PlaceholderResponse(BaseModel):
    name: str
    example: str


class DefaultCopyResponse(BaseModel):
    title: str
    body: str


class LocaleCopyResponse(BaseModel):
    title: str
    body: str
    isOverride: bool
    updatedAt: datetime | None = None


class NotificationTemplateResponse(BaseModel):
    type: str
    audience: str
    category: str
    description: str
    pushEnabled: bool
    placeholders: list[PlaceholderResponse]
    default: DefaultCopyResponse
    locales: dict[str, LocaleCopyResponse | None]


class NotificationTemplateListResponse(BaseModel):
    templates: list[NotificationTemplateResponse]


class NotificationPreviewResponse(BaseModel):
    title: str
    body: str
