from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class SendResult:
    """Outcome of handing one SMS to a provider.

    `ok` means the provider accepted it for delivery, not that it arrived.
    `code` is the provider's response code, or "network" when the outcome is
    unknown (timeout, connection error, unreadable reply). `unhealthy` tells
    the caller the provider is misconfigured or out of credit, so the next
    sends should not even try.
    """

    ok: bool
    code: str | None = None
    message: str | None = None
    unhealthy: bool = False


class SmsProvider(ABC):
    name: str
    enabled: bool = True

    @abstractmethod
    async def send(self, to_national: str, text: str) -> SendResult:
        """Send one message to a 10-digit Nepali mobile. Report failure, never raise."""

    @abstractmethod
    async def credits(self) -> float | None:
        """Remaining credits, or None when unknown or unavailable."""
