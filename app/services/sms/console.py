import logging

from app.services.sms.base import SendResult, SmsProvider

logger = logging.getLogger(__name__)


class ConsoleSmsProvider(SmsProvider):
    """Development only: prints the message, code included, instead of sending it."""

    name = "console"

    async def send(self, to_national: str, text: str) -> SendResult:
        logger.info("SMS to %s: %s", to_national, text)
        return SendResult(ok=True, code="console")

    async def credits(self) -> float | None:
        return None
