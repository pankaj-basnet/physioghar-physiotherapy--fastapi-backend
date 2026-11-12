from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class PushMessage:
    """One push, independent of the transport that carries it.

    `data` values are strings because FCM data payloads only carry strings.
    """

    title: str
    body: str
    data: dict[str, str]
    channel_id: str


class PushStatus(StrEnum):
    OK = "OK"
    # The token will never work again (app uninstalled, token rotated, wrong
    # sender); the caller deletes it.
    INVALID_TOKEN = "INVALID_TOKEN"
    # Network, quota or server trouble: worth ignoring, not worth deleting.
    ERROR = "ERROR"


@dataclass(frozen=True)
class PushResult:
    status: PushStatus
    detail: str = ""

    @classmethod
    def ok(cls) -> "PushResult":
        return cls(PushStatus.OK)

    @classmethod
    def invalid_token(cls, detail: str = "") -> "PushResult":
        return cls(PushStatus.INVALID_TOKEN, detail)

    @classmethod
    def error(cls, detail: str = "") -> "PushResult":
        return cls(PushStatus.ERROR, detail)


class PushProvider(ABC):
    @abstractmethod
    async def send(self, token: str, message: PushMessage) -> PushResult:
        """Deliver one message. Implementations report failure, never raise."""


def token_hint(token: str) -> str:
    """A token is a credential for that device: logs get a short prefix only."""
    return f"{token[:8]}..."
