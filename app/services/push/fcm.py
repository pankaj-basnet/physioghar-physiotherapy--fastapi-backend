import json
import logging
import threading

import anyio.to_thread
import firebase_admin
from firebase_admin import credentials, messaging

from app.services.push.base import PushMessage, PushProvider, PushResult, token_hint

logger = logging.getLogger(__name__)

_APP_NAME = "pvc-push"

# FCM error codes that mean this token is dead. INVALID_ARGUMENT is left out:
# FCM answers it for a bad payload as well as a bad token, and one bad payload
# must not wipe every user's device registration.
_DEAD_TOKEN_ERRORS = (
    messaging.UnregisteredError,
    messaging.SenderIdMismatchError,
)


class FcmPushProvider(PushProvider):
    """Firebase Cloud Messaging (HTTP v1) through firebase-admin."""

    def __init__(self, credentials_json: str = "", credentials_file: str = ""):
        self._credentials_json = credentials_json
        self._credentials_file = credentials_file
        self._app: firebase_admin.App | None = None
        self._lock = threading.Lock()

    def _get_app(self) -> firebase_admin.App:
        """Initialise the Firebase app once, on first use, so the API boots
        without Firebase and a bad key only costs the pushes, not the server."""
        with self._lock:
            if self._app is None:
                try:
                    self._app = firebase_admin.get_app(_APP_NAME)
                except ValueError:
                    source = (
                        json.loads(self._credentials_json)
                        if self._credentials_json
                        else self._credentials_file
                    )
                    self._app = firebase_admin.initialize_app(
                        credentials.Certificate(source), name=_APP_NAME
                    )
            return self._app

    def _send_sync(self, token: str, message: PushMessage) -> None:
        messaging.send(
            messaging.Message(
                token=token,
                notification=messaging.Notification(
                    title=message.title, body=message.body
                ),
                data=message.data,
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(
                        channel_id=message.channel_id
                    ),
                ),
                apns=messaging.APNSConfig(
                    payload=messaging.APNSPayload(
                        aps=messaging.Aps(sound="default")
                    )
                ),
            ),
            app=self._get_app(),
        )

    async def send(self, token: str, message: PushMessage) -> PushResult:
        try:
            await anyio.to_thread.run_sync(self._send_sync, token, message)
        except _DEAD_TOKEN_ERRORS as exc:
            logger.info("FCM token rejected: %s (%s)", token_hint(token), exc.code)
            return PushResult.invalid_token(exc.code)
        except Exception as exc:
            logger.warning(
                "FCM send failed for %s: %s", token_hint(token), type(exc).__name__
            )
            return PushResult.error(type(exc).__name__)
        return PushResult.ok()
