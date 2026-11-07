from functools import lru_cache

from app.config import settings
from app.services.sms.base import SendResult, SmsProvider


@lru_cache(maxsize=1)
def get_provider() -> SmsProvider:
    """The provider `SMS_PROVIDER` names, built on first use.

    Cached for the process; tests reset it with ``get_provider.cache_clear()``.
    """
    if settings.sms_provider == "sparrow":
        from app.services.sms.sparrow import SparrowSmsProvider

        return SparrowSmsProvider(
            token=settings.sparrow_token.strip(),
            sender_id=settings.sms_sender_id.strip(),
            base_url=settings.sparrow_base_url,
            timeout_seconds=settings.sms_timeout_seconds,
        )
    if settings.sms_provider == "console":
        from app.services.sms.console import ConsoleSmsProvider

        return ConsoleSmsProvider()

    from app.services.sms.none import NoSmsProvider

    return NoSmsProvider()


__all__ = ["SendResult", "SmsProvider", "get_provider"]
