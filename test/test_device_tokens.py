"""FCM device-token storage: upsert by token, scoped deletes, locale fallback."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.services.device_tokens import (
    MAX_DEVICES_PER_USER,
    delete_user_devices,
    list_user_devices,
    normalize_locale,
    register_device,
    unregister_device,
)

TOKEN = "t" * 40


class TestNormalizeLocale:
    def test_supported_locales_pass_through(self):
        assert normalize_locale("en") == "en"
        assert normalize_locale("ne") == "ne"

    def test_unknown_or_missing_falls_back_to_english(self):
        assert normalize_locale("fr") == "en"
        assert normalize_locale("") == "en"
        assert normalize_locale(None) == "en"


class TestRegisterDevice:
    async def test_upserts_by_token_and_assigns_the_caller(self, mock_db):
        await register_device(
            mock_db,
            "user-1",
            token=TOKEN,
            platform="android",
            locale="ne",
            app_version="1.0.0",
        )

        kwargs = mock_db.devicetoken.upsert.call_args.kwargs
        assert kwargs["where"] == {"token": TOKEN}
        create, update = kwargs["data"]["create"], kwargs["data"]["update"]
        assert create["token"] == TOKEN
        assert create["userId"] == update["userId"] == "user-1"
        assert create["locale"] == update["locale"] == "ne"
        assert create["appVersion"] == "1.0.0"
        assert "lastSeenAt" in update

    async def test_unknown_locale_is_stored_as_english(self, mock_db):
        await register_device(
            mock_db, "user-1", token=TOKEN, platform="ios", locale="de"
        )

        data = mock_db.devicetoken.upsert.call_args.kwargs["data"]
        assert data["create"]["locale"] == data["update"]["locale"] == "en"


class TestDeleteAndList:
    async def test_unregister_is_scoped_to_the_owner(self, mock_db):
        await unregister_device(mock_db, "user-1", TOKEN)

        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"token": TOKEN, "userId": "user-1"}
        )

    async def test_delete_user_devices_removes_every_token_of_the_user(self, mock_db):
        await delete_user_devices(mock_db, "user-1")

        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"userId": "user-1"}
        )

    async def test_list_returns_most_recently_seen_first(self, mock_db):
        rows = [MagicMock()]
        mock_db.devicetoken.find_many.return_value = rows

        assert await list_user_devices(mock_db, "user-1") == rows
        mock_db.devicetoken.find_many.assert_awaited_once_with(
            where={"userId": "user-1"}, order={"lastSeenAt": "desc"}
        )


class TestDeviceCap:
    async def test_the_oldest_devices_beyond_ten_are_evicted(self, mock_db):
        mock_db.devicetoken.find_many.return_value = [
            SimpleNamespace(id="old-1"),
            SimpleNamespace(id="old-2"),
        ]

        await register_device(mock_db, "user-1", token=TOKEN, platform="ios")

        mock_db.devicetoken.find_many.assert_awaited_once_with(
            where={"userId": "user-1"},
            order={"lastSeenAt": "desc"},
            skip=MAX_DEVICES_PER_USER,
        )
        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"id": {"in": ["old-1", "old-2"]}}
        )

    async def test_nothing_is_deleted_within_the_cap(self, mock_db):
        mock_db.devicetoken.find_many.return_value = []

        await register_device(mock_db, "user-1", token=TOKEN, platform="ios")

        mock_db.devicetoken.delete_many.assert_not_awaited()

    def test_the_cap_is_ten(self):
        assert MAX_DEVICES_PER_USER == 10
