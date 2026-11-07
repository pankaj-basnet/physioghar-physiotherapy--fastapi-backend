from app.services.sms.base import SendResult, SmsProvider


class NoSmsProvider(SmsProvider):
    """SMS is off. `send_sms` records a skipped row instead of calling it."""

    name = "none"
    enabled = False

    async def send(self, to_national: str, text: str) -> SendResult:
        return SendResult(ok=False, code="disabled", message="SMS is disabled")

    async def credits(self) -> float | None:
        return None
