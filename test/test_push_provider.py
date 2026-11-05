"""Push provider selection and the FCM adapter. Firebase is never contacted."""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from firebase_admin import exceptions, messaging

from app.config import settings
from app.services.push import PushMessage, PushStatus, get_push_provider
from app.services.push.fcm import FcmPushProvider
from app.services.push.null import NullPushProvider

TOKEN = "fcm-token-" + "x" * 40
MESSAGE = PushMessage(
    title="Booking confirmed",
    body="Anita will visit you on Sat, 14 Jun at 10:00.",
    data={"notificationId": "n1", "type": "SESSION_BOOKED", "category": "BOOKINGS"},
    channel_id="bookings",
)
KEY_JSON = json.dumps({"type": "service_account", "project_id": "demo"})


@pytest.fixture(autouse=True)
def fresh_provider_cache():
    get_push_provider.cache_clear()
    yield
    get_push_provider.cache_clear()


class TestProviderSelection:
    def test_null_provider_without_credentials(self, monkeypatch):
        monkeypatch.setattr(settings, "firebase_credentials_json", "")
        monkeypatch.setattr(settings, "firebase_credentials_file", "")

        assert isinstance(get_push_provider(), NullPushProvider)

    def test_fcm_with_json_credentials(self, monkeypatch):
        monkeypatch.setattr(settings, "firebase_credentials_json", KEY_JSON)

        assert isinstance(get_push_provider(), FcmPushProvider)

    def test_fcm_with_a_credentials_file(self, monkeypatch):
        monkeypatch.setattr(settings, "firebase_credentials_json", "")
        monkeypatch.setattr(settings, "firebase_credentials_file", "key.json")

        assert isinstance(get_push_provider(), FcmPushProvider)

    def test_null_provider_when_push_is_disabled(self, monkeypatch):
        monkeypatch.setattr(settings, "firebase_credentials_json", KEY_JSON)
        monkeypatch.setattr(settings, "push_enabled", False)

        assert isinstance(get_push_provider(), NullPushProvider)

    def test_provider_is_cached_until_reset(self, monkeypatch):
        monkeypatch.setattr(settings, "firebase_credentials_json", "")
        monkeypatch.setattr(settings, "firebase_credentials_file", "")
        first = get_push_provider()
        monkeypatch.setattr(settings, "firebase_credentials_json", KEY_JSON)

        assert get_push_provider() is first
        get_push_provider.cache_clear()
        assert isinstance(get_push_provider(), FcmPushProvider)

    def test_building_the_fcm_provider_does_not_touch_firebase(self, monkeypatch):
        monkeypatch.setattr(settings, "firebase_credentials_json", KEY_JSON)

        with patch("app.services.push.fcm.firebase_admin") as firebase:
            get_push_provider()

        firebase.initialize_app.assert_not_called()


class TestNullProvider:
    async def test_reports_ok_and_never_logs_the_full_token(self, caplog):
        with caplog.at_level(logging.DEBUG):
            result = await NullPushProvider().send(TOKEN, MESSAGE)

        assert result.status is PushStatus.OK
        assert TOKEN not in caplog.text


class TestFcmSend:
    async def test_builds_the_contract_message(self):
        provider = FcmPushProvider(credentials_json=KEY_JSON)
        app = MagicMock()
        with (
            patch.object(provider, "_get_app", return_value=app),
            patch("app.services.push.fcm.messaging.send") as send,
        ):
            result = await provider.send(TOKEN, MESSAGE)

        assert result.status is PushStatus.OK
        sent = send.call_args.args[0]
        assert send.call_args.kwargs["app"] is app
        assert sent.token == TOKEN
        assert sent.notification.title == MESSAGE.title
        assert sent.notification.body == MESSAGE.body
        assert sent.data == MESSAGE.data
        assert sent.android.priority == "high"
        assert sent.android.notification.channel_id == "bookings"
        assert sent.apns.payload.aps.sound == "default"

    @pytest.mark.parametrize(
        "error",
        [
            messaging.UnregisteredError("gone"),
            messaging.SenderIdMismatchError("other project"),
        ],
    )
    async def test_dead_token_errors_are_reported_as_invalid_token(self, error):
        provider = FcmPushProvider(credentials_json=KEY_JSON)
        with (
            patch.object(provider, "_get_app"),
            patch("app.services.push.fcm.messaging.send", side_effect=error),
        ):
            result = await provider.send(TOKEN, MESSAGE)

        assert result.status is PushStatus.INVALID_TOKEN

    @pytest.mark.parametrize(
        "error",
        [
            exceptions.UnavailableError("fcm down"),
            exceptions.InvalidArgumentError("bad token or bad payload"),
            messaging.QuotaExceededError("slow down"),
            RuntimeError("boom"),
        ],
    )
    async def test_other_failures_are_transient_errors(self, error):
        provider = FcmPushProvider(credentials_json=KEY_JSON)
        with (
            patch.object(provider, "_get_app"),
            patch("app.services.push.fcm.messaging.send", side_effect=error),
        ):
            result = await provider.send(TOKEN, MESSAGE)

        assert result.status is PushStatus.ERROR

    async def test_a_failure_to_initialise_firebase_is_an_error_not_a_raise(self):
        provider = FcmPushProvider(credentials_json="not json")

        with patch(
            "app.services.push.fcm.firebase_admin.get_app", side_effect=ValueError
        ):
            result = await provider.send(TOKEN, MESSAGE)

        assert result.status is PushStatus.ERROR

    async def test_failure_logs_never_contain_the_full_token(self, caplog):
        provider = FcmPushProvider(credentials_json=KEY_JSON)
        with (
            patch.object(provider, "_get_app"),
            patch(
                "app.services.push.fcm.messaging.send",
                side_effect=messaging.UnregisteredError("gone"),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            await provider.send(TOKEN, MESSAGE)

        assert TOKEN not in caplog.text


class TestFcmAppInitialisation:
    def test_initialises_once_and_lazily_from_json(self):
        provider = FcmPushProvider(credentials_json=KEY_JSON)
        with (
            patch(
                "app.services.push.fcm.firebase_admin.get_app", side_effect=ValueError
            ),
            patch("app.services.push.fcm.firebase_admin.initialize_app") as init,
            patch("app.services.push.fcm.credentials.Certificate") as certificate,
        ):
            first = provider._get_app()
            second = provider._get_app()

        assert first is second
        init.assert_called_once()
        certificate.assert_called_once_with(json.loads(KEY_JSON))

    def test_initialises_from_a_file_path(self):
        provider = FcmPushProvider(credentials_file="key.json")
        with (
            patch(
                "app.services.push.fcm.firebase_admin.get_app", side_effect=ValueError
            ),
            patch("app.services.push.fcm.firebase_admin.initialize_app"),
            patch("app.services.push.fcm.credentials.Certificate") as certificate,
        ):
            provider._get_app()

        certificate.assert_called_once_with("key.json")
