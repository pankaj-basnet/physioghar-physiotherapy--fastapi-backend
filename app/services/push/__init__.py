from functools import lru_cache

from app.config import settings
from app.services.push.base import PushMessage, PushProvider, PushResult, PushStatus


@lru_cache(maxsize=1)
def get_push_provider() -> PushProvider:
    """FCM when push is enabled and a service account is configured, else a no-op.

    Cached for the process; tests reset it with ``get_push_provider.cache_clear()``.
    """
    credentials_json = settings.firebase_credentials_json.strip()
    credentials_file = settings.firebase_credentials_file.strip()
    if not settings.push_enabled or not (credentials_json or credentials_file):
        from app.services.push.null import NullPushProvider

        return NullPushProvider()

    from app.services.push.fcm import FcmPushProvider

    return FcmPushProvider(credentials_json, credentials_file)


__all__ = [
    "PushMessage",
    "PushProvider",
    "PushResult",
    "PushStatus",
    "get_push_provider",
]
