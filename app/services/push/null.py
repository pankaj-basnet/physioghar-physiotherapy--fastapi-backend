import logging

from app.services.push.base import PushMessage, PushProvider, PushResult, token_hint

logger = logging.getLogger(__name__)


class NullPushProvider(PushProvider):
    """Used when push is off or no Firebase credentials are configured."""

    async def send(self, token: str, message: PushMessage) -> PushResult:
        logger.debug(
            "Push not sent (no provider configured): %s -> %s",
            message.data.get("type", ""),
            token_hint(token),
        )
        return PushResult.ok()
